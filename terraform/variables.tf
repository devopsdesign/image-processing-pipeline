variable "aws_region" {
  description = "AWS region for all resources."
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Name prefix applied to every resource."
  type        = string
  default     = "cloudsight-intake"
}

variable "sns_email" {
  description = "Email address subscribed to the processing notification topic. A confirmation email is sent on first apply."
  type        = string

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.sns_email))
    error_message = "sns_email must be a valid email address."
  }
}

variable "use_rekognition" {
  description = "Enable Amazon Rekognition analysis. false = metadata-only mode, which keeps the stack inside the AWS Always-Free tier (Rekognition free tier lasts only 12 months)."
  type        = bool
  default     = false
}

variable "rekognition_min_confidence" {
  description = "DetectLabels MinConfidence floor (0-100). Lower surfaces more, weaker guesses instead of an empty result."
  type        = number
  default     = 50

  validation {
    condition     = var.rekognition_min_confidence >= 0 && var.rekognition_min_confidence <= 100
    error_message = "rekognition_min_confidence must be between 0 and 100."
  }
}

variable "use_document_ai" {
  description = "Read uploads/documents/* with Gemini. Needs the key in SSM (the deploy workflow stores it). Free tier: Google may review the content and use it to improve its products, so sample documents only."
  type        = bool
  default     = false
}

variable "gemini_model" {
  description = "Gemini model ID for document intake. Pick one with a free tier: https://ai.google.dev/gemini-api/docs/pricing"
  type        = string
  default     = "gemini-3.1-flash-lite"
}

variable "input_retention_days" {
  description = "Days before objects under uploads/ in the input bucket are purged."
  type        = number
  default     = 7
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for the Lambda log group."
  type        = number
  default     = 7
}

variable "dlq_alarm_threshold" {
  description = "Number of visible messages in the DLQ that trips the backlog alarm."
  type        = number
  default     = 1
}

variable "monthly_budget_usd" {
  description = "AWS Budgets monthly cost threshold (USD) for an early warning if this ever stops being free."
  type        = number
  default     = 5
}

variable "tags" {
  description = "Extra tags merged onto every resource."
  type        = map(string)
  default     = {}
}

# ---------------------------------------------------------------------------
# Healthcare triage extension (Cognito auth, role-based routing)
# ---------------------------------------------------------------------------

variable "doctor_email" {
  description = "Doctor/health-worker inbox for medical-branch escalation emails. Empty = reuse sns_email."
  type        = string
  default     = ""
}

variable "owner_email" {
  description = "Bootstrap Owner account email (Cognito). Empty = reuse sns_email."
  type        = string
  default     = ""
}

variable "lambda_reserved_concurrency" {
  description = "Hard cap on concurrent processor Lambda invocations - bounds worst-case Rekognition spend / abuse blast radius."
  type        = number
  default     = 5
}

variable "medical_confidence_threshold" {
  description = "MinConfidence floor for the medical-attention branch specifically - deliberately higher than rekognition_min_confidence, since a false 'no medical attention needed' is the worst failure mode in this app."
  type        = number
  default     = 85

  validation {
    condition     = var.medical_confidence_threshold >= 0 && var.medical_confidence_threshold <= 100
    error_message = "medical_confidence_threshold must be between 0 and 100."
  }
}
