variable "aws_account_id" {
  description = "The 12-digit account this may be created in. Anything else is refused."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "An AWS account id is 12 digits."
  }
}

variable "alert_email" {
  description = "Gets the alarms and the budget warnings. Keep it in terraform.tfvars, which git ignores."
  type        = string
}

variable "image_tag" {
  description = "Tag of the image to run. Empty means nothing runs yet: the first apply creates the registry to push to. Once release_from is set, GitHub decides the version and this is only where it started."
  type        = string
  default     = ""
}

variable "staff" {
  description = "Who runs the platform, and the identity provider they sign in through. Setting it ends demo mode."
  type = object({
    issuer    = string
    client_id = string
    people    = list(object({ id = string, email = string, roles = list(string) }))
  })
  default = null

  validation {
    condition = var.staff == null ? true : (
      startswith(var.staff.issuer, "https://") && length(var.staff.people) > 0
      && alltrue([for p in var.staff.people : length(p.roles) > 0 && length(setsubtract(p.roles, ["fde", "platform_admin"])) == 0])
    )
    error_message = "Give an https issuer and at least one person, each with the role fde, platform_admin or both."
  }
}

variable "app_cpu" {
  description = "The web app's processor, in Fargate units: 512 is half a CPU. It gets twice as many MB of memory. More makes pages and client tests faster, and costs more."
  type        = number
  default     = 512

  validation {
    condition     = contains([512, 1024, 2048], var.app_cpu)
    error_message = "Use 512, 1024 or 2048."
  }
}

variable "app_copies" {
  description = "Copies of the web app, spread over two zones. With 2, one can fail while the other keeps answering."
  type        = number
  default     = 1

  validation {
    condition     = contains([1, 2, 3, 4], var.app_copies)
    error_message = "Use 1 to 4. The database is small, and every copy connects to it."
  }

  validation {
    condition     = var.app_copies == 1 || var.staff != null
    error_message = "More copies need staff: the demo counts each visitor's runs in memory, so every copy would allow the full number."
  }
}

variable "standby_database" {
  description = "Keeps a second copy of the database in the other zone, which takes over if the first fails."
  type        = bool
  default     = false
}

variable "nat_gateway" {
  description = "Takes the public addresses off the app and the workers. They then go out through one NAT gateway."
  type        = bool
  default     = false
}

variable "firewall" {
  description = "Puts a web firewall (AWS WAF) in front of the site: AWS's own rules, and a limit on requests from one address."
  type        = bool
  default     = false
}

variable "clients_repo" {
  description = "The private GitHub repository that holds clients' settings, with GitHub's own numbers: owner@123/name@456. Its main branch may change them. Empty means none."
  type        = string
  default     = ""

  validation {
    condition     = var.clients_repo == "" || can(regex("^[A-Za-z0-9-]+@[0-9]+/[A-Za-z0-9._-]+@[0-9]+$", var.clients_repo))
    error_message = "Write it as owner@123/name@456. The numbers stop someone who takes over an abandoned name."
  }

  validation {
    condition     = var.clients_repo == "" || var.staff != null
    error_message = "Clients come from GitHub only on a real site, so set staff first."
  }
}

variable "release_from" {
  description = "The GitHub repository whose main branch may release new versions, with GitHub's own numbers for the owner and the repository: owner@123/name@456. Empty means releases are made by hand."
  type        = string
  default     = ""

  validation {
    condition     = var.release_from == "" || can(regex("^[A-Za-z0-9-]+@[0-9]+/[A-Za-z0-9._-]+@[0-9]+$", var.release_from))
    error_message = "Write it as owner@123/name@456. The numbers stop someone who takes over an abandoned name."
  }

  validation {
    condition     = var.release_from == "" || var.image_tag != ""
    error_message = "Release the first version by hand and set image_tag."
  }
}

variable "aws_logins" {
  description = "Groups from the staff provider that may sign in to AWS for an hour at a time: engineers see, admins change. IAM Identity Center has to know both groups first. Null means none."
  type        = object({ engineers = string, admins = string })
  default     = null

  validation {
    condition     = var.aws_logins == null ? true : (var.aws_logins.engineers != "" && var.aws_logins.admins != "" && var.aws_logins.engineers != var.aws_logins.admins)
    error_message = "Name two different groups."
  }
}

variable "audit_trail" {
  description = "Keeps a record of who changed what in the AWS account, for a year."
  type        = bool
  default     = false
}

variable "workers" {
  description = "Copies of the worker that runs agents from the queue. 0 means no queue: the app runs them itself."
  type        = number
  default     = 0
}

variable "bedrock_models" {
  description = "Claude models the agents may use on Amazon Bedrock, by inference profile. The first is the one a client can be switched to on the site. Empty means none."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.bedrock_models : can(regex("^(us|global)\\.anthropic\\.claude-[a-z0-9.:-]+$", m))])
    error_message = "Name each model in full, such as us.anthropic.claude-haiku-5-5. Wildcards aren't allowed."
  }
}

variable "mail_domain" {
  description = "Where clients' email addresses live, such as mail.example.com. Use a subdomain that gets no mail today. Empty means no email."
  type        = string
  default     = ""

  validation {
    condition     = var.mail_domain == "" || can(regex("^[a-z0-9-]+(\\.[a-z0-9-]+){2,}$", var.mail_domain))
    error_message = "Use a subdomain in lower case, such as mail.example.com. On the domain itself this would take over all its mail."
  }

  validation {
    condition     = var.mail_domain == "" || var.staff != null
    error_message = "Email needs staff: in demo mode the site accepts no documents."
  }
}

variable "site_domain" {
  description = "The site's own address, such as app.example.com. This only makes its certificate. Empty means CloudFront's address."
  type        = string
  default     = ""

  validation {
    condition     = var.site_domain == "" || can(regex("^[a-z0-9-]+(\\.[a-z0-9-]+){2,}$", var.site_domain))
    error_message = "Use a subdomain in lower case, such as app.example.com, with no https:// in front."
  }
}

variable "site_domain_live" {
  description = "Set to true once AWS has issued the certificate. It moves the site to site_domain, and ends every passkey made before."
  type        = bool
  default     = false

  validation {
    condition     = !var.site_domain_live || var.site_domain != ""
    error_message = "Set site_domain first."
  }
}

variable "secrets_version" {
  description = "Raise by one to replace every password and the signing secret. Signs everyone out."
  type        = number
  default     = 1
}

variable "monthly_budget_usd" {
  description = "Emails at 80% spent, and when the month is forecast to pass it. It warns, it doesn't stop anything."
  type        = number
  default     = 75
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "name" {
  type    = string
  default = "switchyard"
}
