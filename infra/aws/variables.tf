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
  description = "Tag of the image to run. Empty means nothing runs yet: the first apply creates the registry to push to."
  type        = string
  default     = ""
}

variable "workers" {
  description = "Copies of the worker that runs agents from the queue. 0 means no queue: the app runs them itself."
  type        = number
  default     = 0
}

variable "bedrock_models" {
  description = "Claude models the agents may use on Amazon Bedrock, by inference profile. Empty means none."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.bedrock_models : can(regex("^(us|global)\\.anthropic\\.claude-[a-z0-9.:-]+$", m))])
    error_message = "Name each model in full, such as us.anthropic.claude-haiku-5-5. Wildcards aren't allowed."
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
