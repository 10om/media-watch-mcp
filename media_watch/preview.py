"""Return a single, bounded image from the indexed local media vault."""
import base64
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from mcp.types import ImageContent, TextContent

FORMATS={
    ".jpg":("image2","mjpeg"), ".jpeg":("image2","mjpeg"),
    ".png":("image2","png"), ".webp":("image2","webp"),
    ".gif":("gif",None), ".mp4":("mov",None), ".webm":("matroska",None),
}
MAX_PREVIEW=512*1024


def preview(store, ref, asset_id, snapshot, at_ms):
    def message(**fields):
        return TextContent(type="text",text=json.dumps(fields,ensure_ascii=False))

    page=store.page(ref,"attachments",snapshot,1,None,asset_id)
    if page["status"]!="ok":
        return [message(status=page["status"])]
    row=page["items"][0]
    value=row.get("value")
    if not isinstance(value,dict) or value.get("kind") not in {"image","video","cover"}:
        return [message(status="not_previewable")]
    digest=value.get("sha256")
    raw_path=value.get("local_path")
    if not isinstance(digest,str) or not re.fullmatch("[a-f0-9]{64}",digest) or asset_id!="file-"+digest or not isinstance(raw_path,str):
        return [message(status="file_not_retained")]
    path=Path(raw_path)
    vault=store.path.parent/"media-watch-assets"
    suffix=path.suffix.lower()
    if (suffix not in FORMATS or path!=vault/(digest+suffix) or vault.is_symlink()
            or path.is_symlink() or not path.is_file()):
        return [message(status="file_not_retained")]
    video=value["kind"]=="video"
    if not video and at_ms:
        return [message(status="timestamp_only_for_video")]
    binary=shutil.which("ffmpeg")
    if not binary:
        return [message(status="ffmpeg_not_found")]
    demuxer,codec=FORMATS[suffix]
    cmd=[binary,"-nostdin","-v","error","-protocol_whitelist","file,pipe","-f",demuxer,"-threads","2"]
    if codec:
        cmd.extend(["-pattern_type","none","-c:v",codec])
    if video:
        cmd.extend(["-ss",f"{at_ms/1000:.3f}"])
    with TemporaryDirectory(prefix="media-preview-") as folder:
        out=Path(folder)/"preview.jpg"
        try:
            proc=subprocess.run([*cmd,"-i",str(path),"-map","0:v:0","-vf",
                "scale=960:960:force_original_aspect_ratio=decrease",
                "-frames:v","1","-threads","1","-q:v","5","-fs",str(MAX_PREVIEW),str(out)],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=12)
            if proc.returncode or not out.is_file() or not 0<out.stat().st_size<=MAX_PREVIEW:
                return [message(status="preview_unavailable")]
            data=out.read_bytes()
        except (OSError,subprocess.TimeoutExpired):
            return [message(status="preview_unavailable")]
    return [message(status="ok",item_ref=ref,snapshot_ref=page["snapshot_ref"],evidence_id=asset_id,
                    requested_at_ms=at_ms if video else None,scope="single_video_frame" if video else "single_image"),
            ImageContent(type="image",data=base64.b64encode(data).decode("ascii"),mimeType="image/jpeg")]
