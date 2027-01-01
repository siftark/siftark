"""手动文件导入契约。顺序也是文件选择器和命令行帮助的展示顺序。"""

IMAGE_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

VIDEO_MIME_BY_SUFFIX = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
}

IMPORT_SUFFIXES = {
    "file": (".html", ".htm", ".md"),
    "image": tuple(IMAGE_MIME_BY_SUFFIX),
    "video": tuple(VIDEO_MIME_BY_SUFFIX),
}
