"""Optional offline speech recognition for a selected segment of a retained video."""
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from .captions import item_with_captions


def transcribe(store, source, native_id, asset_id, model, whisper, start, seconds, language, *, asr_timeout=300):
    model=Path(model).expanduser().resolve()
    binary=Path(whisper).expanduser().resolve()
    ffmpeg=shutil.which("ffmpeg")
    if not model.is_file() or model.suffix!=".pt" or not binary.is_file() or not ffmpeg:
        raise ValueError("transcription requires ffmpeg, a local Whisper CLI executable and local .pt weights")
    if not 0<=start<=43200 or not 1<=seconds<=300:
        raise ValueError("select a segment between 1 and 300 seconds")
    if language is not None and not re.fullmatch("[a-z]{2,3}",language):
        raise ValueError("use a lower-case language code, or omit it for automatic detection")

    def enrich(item):
        asset=next((a for a in item.sections.get("attachments",[]) if a.id==asset_id),None)
        value=asset.value if asset is not None else None
        if not isinstance(value,dict) or value.get("kind") not in {"video","audio"}:
            raise ValueError("choose a retained video or audio attachment")
        digest=value.get("sha256") or ""
        if not isinstance(digest,str) or not re.fullmatch("[a-f0-9]{64}",digest) or asset_id!="file-"+digest:
            raise ValueError("choose a retained video attachment")
        path=Path(value.get("local_path") or "")
        container={".mp4":"mov",".webm":"matroska",".m4a":"mov",".mp3":"mp3"}.get(path.suffix)
        vault=store.path.parent/"media-watch-assets"
        if not container or path!=vault/(digest+path.suffix) or path.is_symlink() or vault.is_symlink() or not path.is_file():
            raise ValueError("the retained video file is unavailable")
        with TemporaryDirectory(prefix="media-speech-") as folder:
            wav=Path(folder)/"speech.wav"
            opts={"stdout":subprocess.DEVNULL,"stderr":subprocess.DEVNULL,"check":True}
            try:
                subprocess.run([ffmpeg,"-nostdin","-v","error","-protocol_whitelist","file,pipe",
                    "-f",container,"-ss",str(start),"-i",str(path),"-t",str(seconds),"-map","0:a:0",
                    "-ac","1","-ar","16000","-c:a","pcm_s16le",str(wav)],timeout=30,**opts)
                cmd=[str(binary),str(wav),"--model",str(model),"--output_dir",folder,
                     "--output_format","srt","--task","transcribe","--device","cpu","--fp16","False",
                     "--threads","2","--verbose","False"]
                if language:
                    cmd.extend(["--language",language])
                subprocess.run(cmd,timeout=asr_timeout,**opts)
                with (Path(folder)/"speech.srt").open("rb") as stream:
                    raw=stream.read(1024*1024+1)
                if len(raw)>1024*1024:
                    raise ValueError("unexpectedly large Whisper output")
            except (OSError,subprocess.SubprocessError):
                raise ValueError("could not transcribe; check the video audio stream and local Whisper installation") from None
        return item_with_captions(item,raw,asset_id,"asr",start*1000,extra={
            "transcription_source":"server_asr","engine":"whisper","model":model.name,"requested_start_ms":start*1000,
            "requested_end_ms":(start+seconds)*1000,"requested_language":language})
    return store.enrich(source,native_id,enrich)
