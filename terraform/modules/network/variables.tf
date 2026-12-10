variable "cluster_name" {
  description = "EKS cluster name used in resource names and discovery tags."
  type        = string
}

variable "vpc_cidr" {
  description = "VPC CIDR."
  type        = string
}

variable "availability_zones" {
  description = "Exactly two caller-supplied AZ names."
  type        = list(string)
}

variable "public_subnet_cidrs" {
  description = "Exactly two public-subnet CIDRs."
  type        = list(string)
}

variable "map_public_ip_on_launch" {
  description = "Whether instances launched in the subnet auto-receive public IPs. Disabled by default to satisfy Trivy AVD-AWS-0164."
  type        = bool
  default     = false
}
