### Changed
- The `guarded` preset asks before common infrastructure teardown commands
  (new rule `infra.teardown`): `terraform`/`tofu`/`terragrunt destroy` and
  `apply -destroy`, `pulumi destroy`, `cdk destroy`, S3 bucket and recursive
  deletes, CloudFormation stack deletes, EC2 terminate, RDS, DynamoDB and EKS
  deletes, GCS bucket and `**` deletes, gcloud instance, SQL, project and
  cluster deletes, `az group delete` and `kubectl delete namespace`. It is a
  list, not every delete: `aws lambda delete-function` or a script calling a
  cloud API is still allowed. Under `strict`, `net.exfil` still denies first.
  Switch it off with `disable = ["infra.teardown"]`.
