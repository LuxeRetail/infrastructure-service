# The host already has Session Manager access through AmazonSSMManagedInstanceCore.
# This inline policy adds exactly what deploy/ec2/publish-ecr.sh needs to create
# repositories and push the locally built images, so the ECR inventory in the
# AWS console reflects what Docker Compose is running on the instance.
#
# The policy is attached out-of-band during the demo as well
# (`aws iam put-role-policy --role-name ... --policy-name ecr-publish`), so
# applying this file is a no-op with the same document.

data "aws_iam_policy_document" "ecr_publish" {
  statement {
    sid       = "GetToken"
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid    = "PushPull"
    effect = "Allow"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:GetDownloadUrlForLayer",
      "ecr:BatchGetImage",
      "ecr:InitiateLayerUpload",
      "ecr:UploadLayerPart",
      "ecr:CompleteLayerUpload",
      "ecr:PutImage",
      "ecr:DescribeRepositories",
      "ecr:DescribeImages",
      "ecr:ListImages",
      "ecr:CreateRepository",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "ecr_publish" {
  name   = "ecr-publish"
  role   = aws_iam_role.instance.name
  policy = data.aws_iam_policy_document.ecr_publish.json
}
