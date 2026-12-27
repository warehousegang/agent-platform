# Passwords are made here, sent to Secrets Manager and RDS, and never written to the Terraform state:
# "ephemeral" values live only while Terraform runs, and "_wo" (write-only) arguments aren't saved.

locals {
  secrets = toset(concat(
    ["owner-db-password", "app-runtime-password", "signing-secret"],
    var.mail_domain == "" ? [] : ["mail-key"], # shared by the mail function and the app
  ))
}

ephemeral "random_password" "new" {
  for_each = local.secrets
  length   = 48
  special  = false
}

resource "aws_secretsmanager_secret" "app" {
  for_each                = local.secrets
  name                    = "${var.name}/${each.key}"
  recovery_window_in_days = 0 # so the whole setup can be deleted and made again the same day
}

resource "aws_secretsmanager_secret_version" "app" {
  for_each                 = local.secrets
  secret_id                = aws_secretsmanager_secret.app[each.key].id
  secret_string_wo         = ephemeral.random_password.new[each.key].result
  secret_string_wo_version = var.secrets_version
}

# Read back what was stored, rather than reusing the value above. If an apply stops halfway, the next one
# makes a new random value, and the database would get a password that the stored secret doesn't match.
ephemeral "aws_secretsmanager_secret_version" "owner" {
  secret_id = aws_secretsmanager_secret_version.app["owner-db-password"].secret_id
}

resource "aws_db_subnet_group" "main" {
  name       = var.name
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_parameter_group" "main" {
  name   = "${var.name}-postgres16"
  family = "postgres16"

  parameter {
    name         = "rds.force_ssl"
    value        = "1"
    apply_method = "pending-reboot" # how AWS reports it; anything else shows as a change on every apply
  }
}

resource "aws_db_instance" "main" {
  identifier     = var.name
  engine         = "postgres"
  engine_version = "16" # what CI tests against
  instance_class = "db.t4g.micro"
  db_name        = "switchyard"

  username            = "switchyard_owner"
  password_wo         = ephemeral.aws_secretsmanager_secret_version.owner.secret_string
  password_wo_version = var.secrets_version

  storage_type      = "gp3"
  allocated_storage = 20
  storage_encrypted = true

  db_subnet_group_name   = aws_db_subnet_group.main.name
  parameter_group_name   = aws_db_parameter_group.main.name
  vpc_security_group_ids = [aws_security_group.database.id]
  publicly_accessible    = false
  multi_az               = var.standby_database # a copy in the other zone that takes over by itself

  backup_retention_period         = 7
  auto_minor_version_upgrade      = true
  apply_immediately               = true
  enabled_cloudwatch_logs_exports = ["postgresql"]
  engine_lifecycle_support        = "open-source-rds-extended-support-disabled" # never bill for an old version

  # In demo mode the data is invented and the app makes it again, so deleting this is allowed. Otherwise it holds
  # real documents: it can't be deleted until this is turned off, and a copy is kept even then.
  deletion_protection       = !local.demo
  skip_final_snapshot       = local.demo
  final_snapshot_identifier = local.demo ? null : "${var.name}-final"
}
