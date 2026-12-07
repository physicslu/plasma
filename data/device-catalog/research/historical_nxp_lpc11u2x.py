"""Project the one exact historical LPC11U2X source in sealed replays only."""
from hashlib import sha1, sha256


def restore_original_lpc11u2x_source(sources, production):
    old = {
        "manufacturer": "NXP",
        "family": "LPC11U2X",
        "path": "../research/nxp-lpc11u24-1-commercial-l1-v1.csv",
        "row_count": 1,
        "git_blob_sha": "0298ee4f8dac009588069adfda932efa7960bcdc",
        "sha256": "ef7dc9ab7f35c5998099ff3eb1245323f74ddabed3b4a574539cf09d36c65abb",
    }
    successor = "../research/nxp-lpc11u2x-7-commercial-l1-v1.csv"
    result = []
    for entry in sources:
        if (entry.get("manufacturer"), entry.get("family"), entry.get("path")) != ("NXP", "LPC11U2X", successor):
            result.append(entry)
            continue
        historical = (production / old["path"]).read_bytes()
        current = (production / successor).read_bytes()
        if (sha256(historical).hexdigest() != old["sha256"]
                or sha1(f"blob {len(historical)}\0".encode() + historical).hexdigest() != old["git_blob_sha"]
                or not current.startswith(historical)
                or entry.get("row_count") != 7
                or sha256(current).hexdigest() != entry.get("sha256")
                or sha1(f"blob {len(current)}\0".encode() + current).hexdigest() != entry.get("git_blob_sha")):
            raise ValueError("LPC11U2X successor failed exact historical source custody")
        result.append(old)
    return result
