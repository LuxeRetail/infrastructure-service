# Single-host EC2 deployment (low cost)

This stack runs the whole LuxeRetail application on **one EC2 instance** with
Docker Compose. It exists because the full ECS/Fargate stack in `../terraform`
costs roughly **$300–500/month**; this variant is roughly **$45–60/month**
(Graviton `t4g.large`, 40 GiB gp3, one public IPv4) and fits inside AWS free
credits for a few months.

It is a demo environment. It has a single point of failure, runs the local-mode
authentication helpers and stores data on the instance. Use `../terraform`
before real customer traffic.

## What it creates

| Resource | Notes |
|---|---|
| VPC + public subnet + internet gateway | 10.60.0.0/16, no NAT gateway |
| Security group | inbound 80/443 from anywhere, 22 only from `ssh_cidr`, all egress |
| EC2 instance | Amazon Linux 2023, `t4g.large` (8 GiB), encrypted 40 GiB gp3 |
| IAM role + instance profile | `AmazonSSMManagedInstanceCore`; no access keys |
| Elastic IP | stable public address |
| Optional Route 53 A record | when `domain_name` and `route53_zone_id` are set |
| Caddy container | terminates TLS, proxies only to the frontend on 127.0.0.1:3000 |

On first boot the instance clones all eight repositories from
`github.com/<github_org>` at `repo_branch`, builds the images one at a time,
starts the data stores, mints internal service tokens, starts the services and
then starts Caddy.

## Cost

| Item | Approx. monthly |
|---|---|
| `t4g.large` on-demand (ap-south-1) | ~$42 |
| Public IPv4 (Elastic IP) | ~$3.60 |
| 40 GiB gp3 | ~$3.20 |
| **Total** | **~$49** |

Free-tier/credits: a new AWS account can cover this with the free-plan credits.
Stop the instance (`aws ec2 stop-instances`) when not demoing; the EIP and EBS
volume still incur small charges. `terraform destroy` removes everything.

## Prerequisites

- AWS CLI v2 authenticated (`aws sts get-caller-identity` works)
- Terraform 1.6+
- Permission to create VPC, EC2, IAM, EIP and (optionally) Route 53 resources

## Deploy

```powershell
cd infrastructure-service\terraform-ec2
Copy-Item terraform.tfvars.example terraform.tfvars
# edit terraform.tfvars: set domain_name/acme_email if you have a hostname

terraform init
terraform fmt -check
terraform validate

# Review first. This creates real, billable resources.
terraform plan -out ec2.tfplan
terraform apply ec2.tfplan
```

Watch the first boot:

```powershell
aws ssm start-session --target (terraform output -raw instance_id) --region ap-south-1
sudo tail -f /var/log/luxeretail-bootstrap.log
```

The first build takes roughly 15–30 minutes on `t4g.large`. The storefront is
ready when the log prints `LuxeRetail is starting at ...`.

```powershell
terraform output url
```

## HTTPS

Without `domain_name` the storefront is served over plain HTTP on the Elastic
IP. To enable HTTPS:

1. Point a DNS `A` record at the Elastic IP **before** applying, or set
   `route53_zone_id` so Terraform creates it.
2. Set `domain_name` and `acme_email` in `terraform.tfvars`.
3. Apply. Caddy requests a Let's Encrypt certificate on first boot; give DNS a
   minute to propagate. Caddy retries automatically.

Ports 80 and 443 must be reachable from the internet for the ACME challenge.

## Operations

```powershell
# Restart everything
aws ssm start-session --target <instance-id>
cd /opt/luxeretail/infrastructure-service
docker compose -f compose.yaml -f deploy/ec2/compose.prod.yaml \
  --env-file /opt/luxeretail/.env --env-file /opt/luxeretail/tokens.env restart

# Re-clone the branch and rebuild (safe to re-run; secrets are preserved)
sudo /opt/luxeretail/infrastructure-service/deploy/ec2/bootstrap.sh

# Logs
docker compose -f compose.yaml -f deploy/ec2/compose.prod.yaml logs -f order-service

# Tail Caddy / TLS issues
docker logs luxeretail-caddy-1
```

The bootstrap script is fetched with the repository, so a re-run also picks up
new code. `terraform apply` does **not** replace the instance when the script
changes (`user_data_replace_on_change = false`); run the script over SSM.

## Security notes

- The browser only talks to the frontend through Caddy. The gateway, services
  and databases are bound to `127.0.0.1` and are not publicly reachable.
- SSH is closed unless `ssh_cidr` (and `key_name`) are set. Prefer SSM.
- `.env` and `tokens.env` are generated on the instance with `openssl rand`,
  stored with mode `0600`, and never committed.
- `LOCAL_JWT_TTL_SECONDS` is one year so the internal service tokens do not
  expire between deployments. The frontend session cookie is still limited to
  8 hours. Rotate by deleting `tokens.env` and re-running bootstrap.
- Local-mode login lets any visitor sign in with an email address (and choose
  the STAFF demo role). Do not treat this deployment as a real storefront.

## Destroy

```powershell
terraform destroy
```

The instance and its data volumes are deleted. Database contents are not backed
up. See `../../docs/disaster-recovery.md` for the ECS/RDS strategy used in
production.
