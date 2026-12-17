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
  # For multi-arch images, GitHub reads the description from the index and not
  # from the image labels. Keep it in sync with the label in the Dockerfile.
  annotations = [
    "index:org.opencontainers.image.description=K8s sidecar image to collect configmaps and secrets as files"
  ]
}
group "default" {
  targets = ["k8s-sidecar"]
}
