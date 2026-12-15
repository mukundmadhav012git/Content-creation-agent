variable "project" {
  type    = string
  default = "shoonya-social-agent"
}

variable "region" {
  type    = string
  default = "ap-south-1" # Mumbai
}

variable "app_env" {
  description = "staging or prod"
  type        = string
  default     = "staging"
}

variable "force_mock" {
  description = "Keep every integration mocked (first deploy: see the pipeline run on AWS before any keys exist)"
  type        = bool
  default     = true
}

variable "image_tag" {
  type    = string
  default = "latest"
}

variable "certificate_arn" {
  description = "ACM certificate for HTTPS. Slack interactivity and Meta need an HTTPS URL. Empty = HTTP only."
  type        = string
  default     = ""
}

variable "public_base_url" {
  description = "Public URL of the API, e.g. https://agents.example.com (used in links and callbacks)"
  type        = string
  default     = ""
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "task_cpu" {
  type    = number
  default = 1024
}

variable "task_memory" {
  type    = number
  default = 2048 # FFmpeg rendering needs headroom
}

variable "schedules" {
  description = "EventBridge Scheduler expressions for each agent cycle (UTC unless a timezone is set)"
  type = map(object({
    expression = string
    command    = list(string)
  }))
  default = {
    research    = { expression = "rate(2 hours)", command = ["research"] }
    plan        = { expression = "cron(0 8 * * ? *)", command = ["plan"] } # 08:00 in schedule_timezone
    publish_due = { expression = "rate(15 minutes)", command = ["publish-due"] }
    analytics   = { expression = "rate(1 hour)", command = ["analytics"] }
  }
}

variable "schedule_timezone" {
  type    = string
  default = "Asia/Kolkata"
}
