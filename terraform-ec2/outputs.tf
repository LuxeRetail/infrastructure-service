output "instance_id" {
  description = "EC2 instance id. Use it as the target for SSM Session Manager."
  value       = aws_instance.app.id
}

output "public_ip" {
  description = "Stable Elastic IP of the storefront."
  value       = aws_eip.app.public_ip
}

output "url" {
  description = "Public URL of the storefront."
  value       = local.url
}

output "scheme" {
  description = "http until a domain and certificate are configured, then https."
  value       = local.scheme
}

output "ssm_command" {
  description = "Open a shell on the instance without SSH."
  value       = "aws ssm start-session --target ${aws_instance.app.id} --region ${var.aws_region}"
}

output "ssh_command" {
  description = "SSH command when key_name and ssh_cidr are set."
  value       = var.key_name != "" && var.ssh_cidr != "" ? "ssh -i <path-to-${var.key_name}.pem> ec2-user@${aws_eip.app.public_ip}" : ""
}

output "bootstrap_log_command" {
  description = "Tail the first-boot log after connecting with SSM."
  value       = "sudo tail -f /var/log/luxeretail-bootstrap.log"
}
