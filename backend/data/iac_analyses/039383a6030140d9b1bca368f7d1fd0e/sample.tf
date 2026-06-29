resource "aws_instance" "app" {
  instance_type = "t3.micro"
}
resource "aws_s3_bucket" "assets" {}