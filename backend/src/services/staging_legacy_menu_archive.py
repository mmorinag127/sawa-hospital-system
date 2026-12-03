"""Verified missing menu archives from the May staging migration."""

_MISSING = {
    "AUD1773633269333415": (
        "gs://sawahospitalsystem-stg-raw/monthly-menu-uploads/2026-03/2026/03/16/ec8b9e7ef57cda65f8f929d4-2026.3_.xlsm",
        "ec8b9e7ef57cda65f8f929d4e9c19d0991a88d5b235f69fd71806216900e06e3",
    ),
    "AUD1775095872343788": (
        "gs://sawahospitalsystem-stg-raw/monthly-menu-uploads/2026-03/2026/04/02/18d3b270b85cf85f98405475-2026.4_.xlsm",
        "18d3b270b85cf85f984054758454f0e2163430fd3ba8b2780d3e22600905dfda",
    ),
    "AUD177629887264bba8": (
        "gs://sawahospitalsystem-stg-raw/monthly-menu-uploads/2026-04/2026/04/16/18d3b270b85cf85f98405475-2026.4_.xlsm",
        "18d3b270b85cf85f984054758454f0e2163430fd3ba8b2780d3e22600905dfda",
    ),
    "AUD17786689603d5a14": (
        "gs://sawahospitalsystem-stg-raw/monthly-menu-uploads/2026-05/2026/05/13/09dea5b56d9c92031607a089-2026.5_.xlsm",
        "09dea5b56d9c92031607a08907137162854c7e086f4e0dd5566d38261b5bcf59",
    ),
}


def missing_legacy_menu_archive(upload_id, metadata):
    expected = _MISSING.get(upload_id)
    return expected is not None and expected == (
        metadata.get("file_uri"), metadata.get("content_sha256"),
    )
