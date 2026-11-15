"""Finite QEMU guest releases and their reviewed source identities."""

from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class GuestImage:
    """A source declaration; actual guest and package qualification is separate."""

    release: str
    source_url: str
    sha256: str | None
    download_name: str
    qcow2_name: str
    system_python: tuple[int, int]

    def identity(self):
        """Return the source identity recorded in new release-specific caches."""
        result = asdict(self)
        result["system_python"] = list(self.system_python)
        return result

    def role_variables(self):
        """Bind the existing image roles without exposing arbitrary sources."""
        return {
            "qemu_os_image_source_url": self.source_url,
            "qemu_os_image_source_sha256": self.sha256,
            "qemu_os_image_download_name": self.download_name,
            "qemu_os_image_qcow2_name": self.qcow2_name,
            "qemu_base_source_name": self.qcow2_name,
        }


_IMAGES = (
    GuestImage("20.04", "https://cloud-images.ubuntu.com/releases/focal/release/"
               "ubuntu-20.04-server-cloudimg-amd64.img", None,
               "ubuntu2004.img", "ubuntu2004.qcow2", (3, 8)),
    # Official dated SHA256SUMS and package-manifest metadata were inspected.
    # This pin confers no acquired-image, signature or runtime qualification.
    GuestImage("22.04", "https://cloud-images.ubuntu.com/releases/jammy/release-20261020/"
               "ubuntu-22.04-server-cloudimg-amd64.img",
               "2099e63da0b822ef8e05e3d596c1b402eaaae658fc08ab919cb8495bfcdc488b",
               "ubuntu2204-20261020.img", "ubuntu2204-20261020.qcow2", (3, 10)),
)


def guest_image(release="20.04"):
    """Select one exact guest cohort, retaining the historical omitted default."""
    for image in _IMAGES:
        if isinstance(release, str) and release == image.release:
            return image
    raise ValueError("QEMU guest_release must be '20.04' or '22.04'")
