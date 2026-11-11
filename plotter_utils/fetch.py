import os
import shutil
import urllib.request
from urllib.parse import unquote, urlparse

__all__ = ["download_file"]


def download_file(url, folder_name=".", file_name=None, timeout=30):
    """
    Downloads a file from a URL.

    Parameters:
    - url (str): The target URL (http or https).
    - folder_name (str): Destination folder. Defaults to '.' (present working directory).
    - file_name (str, optional): Custom name for the file. Auto-extracted from URL if omitted.
    - timeout (float): Seconds to wait on the connection before giving up.

    Returns:
    - str: The absolute path to the downloaded file.

    The file is written under a temporary name and renamed when complete, so a failed
    download never leaves a half-written file behind (or overwrites a good one).
    """
    parsed_url = urlparse(url)
    if parsed_url.scheme not in ("http", "https"):
        raise ValueError(f"Only http and https URLs can be downloaded, got {url!r}")

    # 1. Create the destination folder if it doesn't exist
    os.makedirs(folder_name, exist_ok=True)

    # 2. Auto-name the file from the URL path if not provided
    if not file_name:
        file_name = os.path.basename(unquote(parsed_url.path))
        # Fallback if the URL ends in a trailing slash or lacks a filename
        if not file_name:
            file_name = "downloaded_file"

    # 3. Resolve the complete absolute path
    dest_path = os.path.abspath(os.path.join(folder_name, file_name))

    # 4. Perform the download
    print(f"Downloading to: {dest_path}")
    req = urllib.request.Request(url, headers={"User-Agent": "my-plotter-server/1.0"})
    partial = dest_path + ".part"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, open(partial, "wb") as f:
            shutil.copyfileobj(r, f)
        os.replace(partial, dest_path)
    finally:
        if os.path.exists(partial):
            os.remove(partial)

    return dest_path
