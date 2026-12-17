# Set by the release workflows, empty in local builds
variable "VERSION" {
  default = ""
}
variable "REVISION" {
  default = ""
}
variable "RELEASE_METADATA" {
  default = {
    "org.opencontainers.image.version"  = VERSION
    "org.opencontainers.image.revision" = REVISION
  }
}
# Keep in sync with the labels in the Dockerfile
variable "IMAGE_METADATA" {
  default = {
    "org.opencontainers.image.title"       = "k8s-sidecar"
    "org.opencontainers.image.description" = "K8s sidecar image to collect configmaps and secrets as files"
    "org.opencontainers.image.source"      = "https://github.com/kiwigrid/k8s-sidecar"
    "org.opencontainers.image.licenses"    = "MIT"
  }
}
# Definiert das Haupt-Target für den Multi-Arch-Build
target "k8s-sidecar" {
  platforms = [
    "linux/amd64",
    "linux/arm64",
    "linux/arm/v7",
    "linux/ppc64le",
    "linux/riscv64",
    "linux/s390x"
  ]
  # Tags are dynamically defined in workflows, so we leave this empty here
  tags = []
  # The other labels are set in the Dockerfile
  labels = { for key, value in RELEASE_METADATA : key => value if value != "" }
  # Labels only end up in the images of the single platforms. GitHub and other
  # tools read the metadata of a multi-arch image from the index.
  annotations = [
    for key, value in merge(IMAGE_METADATA, RELEASE_METADATA) : "index:${key}=${value}" if value != ""
  ]
}
group "default" {
  targets = ["k8s-sidecar"]
}
