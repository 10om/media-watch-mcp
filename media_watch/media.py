"""Inspect and enrich retained resources without additional platform requests."""
import base64
from . import platform_compat as fcntl
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

from .preview import preview
from .speech import transcribe
from .models import Coverage, Evidence

AV_FORMATS={'.mp4':'mov','.webm':'matroska','.m4a':'mov','.mp3':'mp3'}
FINGERPRINT=re.compile(r'[0-9a-f]{64}\Z')


def retained_path(vault,row):
    value=row.get('value')
    if not isinstance(value,dict):
        return None
    digest=value.get('sha256')
    raw=value.get('local_path')
    if not isinstance(digest,str) or not FINGERPRINT.fullmatch(digest) or not isinstance(raw,str):
        return None
    path=Path(raw)
    if (row['id']=='file-'+digest and path==vault/(digest+path.suffix)
            and path.suffix and not vault.is_symlink() and not path.is_symlink() and path.is_file()):
        return path
    return None

def manifest(store,ref,snapshot=None,cursor=None):
    item=store.item(ref,snapshot)
    if item['status']!='ok':
        return item
    page=store.page(ref,'attachments',item['snapshot_ref'],30,cursor)
    assets=[]
    for row in page.get('items',[]):
        v=row.get('value') or {}
        if not isinstance(v,dict):
            continue
        vault=store.path.parent/'media-watch-assets'
        path=retained_path(vault,row)
        url=row.get('url') or v.get('reference')
        try:
            parts=urlsplit(url) if isinstance(url,str) else None
            if not parts or parts.scheme not in ('https','http') or not parts.hostname or parts.username is not None:
                url=None
        except ValueError:
            url=None
        playback=v.get('playback') if v.get('playback') in ('direct','mse_blob','prohibited') else 'unknown'
        reason=('author_download_disabled' if playback=='prohibited' else
                'local_file_retained' if path else
                'local_file_missing' if v.get('sha256') else
                'browser_stream_requires_authorized_local_file' if playback=='mse_blob' else
                'direct_reference_not_retained' if playback=='direct' else
                'playback_mode_unverified')
        assets.append({'evidence_id':row['id'],'kind':v.get('kind','reference'),'name':row.get('text'),
                       'state':'local_file' if path else 'reference_only' if url else 'unavailable',
                       'retained':bool(path),'playback':playback,'reason':reason,
                       'media_role':v.get('media_role') or ('soundtrack_reference' if v.get('source_field')=='music_download_url' else None),
                       'retention_reason':None if path else 'local_file_missing' if v.get('sha256') else 'no_retained_file',
                       'path':str(path) if path else None,
                       'bytes':v.get('bytes') if path else None,'duration_ms':v.get('duration_ms'),
                       'image_number':row.get('image_number'),'url':url,
                       'derived_from_asset_id':v.get('derived_from_asset_id'),'source_window_ms':v.get('source_window_ms')})
    return {'status':'ok','item_ref':ref,'snapshot_ref':item['snapshot_ref'],'assets':assets,
            'next_cursor':page.get('next_cursor'),'coverage':item['coverage'],
            'transcription_state':item['transcription_state'],'transcription_sources':item['transcription_sources'],
            'ocr_available':bool(shutil.which('tesseract')),'scope':'observed_resources_only'}

def speech_assets(store, ref):
    observed=manifest(store,ref)
    if observed['status']!='ok':
        return [], observed['status']
    assets=list(observed['assets'])
    cursor=observed['next_cursor']
    while cursor:
        page=manifest(store,ref,observed['snapshot_ref'],cursor)
        if page['status']!='ok':
            return [],page['status']
        assets.extend(page['assets'])
        cursor=page['next_cursor']
    media=[row for row in assets if row['kind'] in ('audio','video')]
    if any(row['playback']=='prohibited' for row in media):
        return [], 'author_download_disabled'
    usable=[row for row in media if row['retained'] and not row['derived_from_asset_id']
            and row['media_role']!='soundtrack_reference']
    usable.sort(key=lambda row: row['kind']!='video')
    if usable:
        return usable, None
    if any(row['playback']=='mse_blob' for row in media):
        return [], 'browser_stream_requires_authorized_local_file'
    return [], 'no_retained_audio_or_video'


def transcribe_window(store,cfg,ref,asset,start,seconds,language=None):
    if not cfg or not cfg.speech:
        return {'status':'unsupported','reason':'local_transcription_not_configured'}
    item=store.item(ref,None)
    if item['status']!='ok':
        return item
    assets,reason=speech_assets(store,ref)
    if not any(row['evidence_id']==asset for row in assets):
        return {'status':'transcription_unavailable','reason':reason or 'choose_original_retained_audio_or_video'}
    with store.connect() as db:
        previous=db.execute('''SELECT 1 FROM evidence WHERE seq=? AND section='transcript'
                AND json_extract(data,'$.asset_id')=? AND json_extract(data,'$.origin')='asr'
                AND json_extract(data,'$.value.requested_start_ms')=?
                AND json_extract(data,'$.value.requested_end_ms')=?
                AND json_extract(data,'$.value.model')=?
                AND json_extract(data,'$.value.requested_language') IS ? LIMIT 1''',
                (item['snapshot_ref'],asset,start*1000,(start+seconds)*1000,
                 Path(cfg.speech['model']).name,language)).fetchone()
    if previous:
        return {'status':'ok','reused':True,'item_ref':ref,'snapshot_ref':item['snapshot_ref'],
                'scope':'requested_audio_window','start_seconds':start,'seconds':seconds}
    try:
        with store.path.with_suffix(store.path.suffix+'.asr.lock').open('a') as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                return {'status':'busy','reason':'transcription_busy','retry_after_seconds':15}
            transcribe(store,item['source'],item['native_id'],asset,cfg.speech['model'],cfg.speech['whisper'],
                       start,seconds,language,asr_timeout=100)
    except (OSError,ValueError):
        return {'status':'failed','reason':'local_transcription_unavailable','item_ref':ref}
    return {'status':'ok','item_ref':ref,'snapshot_ref':store.item(ref,None)['snapshot_ref'],
            'scope':'requested_audio_window','start_seconds':start,'seconds':seconds}


def ocr(store,ref,asset,at_ms,language):
    binary=shutil.which('tesseract')
    if not binary:
        return {'status':'unsupported','reason':'tesseract_not_installed'}
    item=store.item(ref,None)
    if item['status']!='ok':
        return item
    frame=preview(store,ref,asset,item['snapshot_ref'],at_ms)
    if len(frame)!=2:
        return {'status':'unsupported','reason':'retained_image_or_video_frame_unavailable'}
    with TemporaryDirectory(prefix='media-ocr-') as folder:
        path=Path(folder)/'frame.jpg'
        path.write_bytes(base64.b64decode(frame[1].data))
        try:
            p=subprocess.run([binary,str(path),'stdout','-l',language,'--psm','11'],
                             stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=20,check=True)
        except (OSError,subprocess.SubprocessError):
            return {'status':'failed','reason':'local_ocr_or_language_data_unavailable'}
    text=p.stdout.decode('utf-8','replace').strip()[:16000]
    if not text:
        return {'status':'unverified_empty','reason':'no_text_recognized_in_sample'}
    ident='ocr-'+hashlib.sha256(f'{asset}:{at_ms}:{language}'.encode()).hexdigest()
    def update(record):
        att=next((r for r in record.sections.get('attachments',[]) if r.id==asset),None)
        if att is None:
            raise ValueError('asset no longer present')
        rows=[r for r in record.sections.get('image_text',[]) if r.id!=ident]
        timed=isinstance(att.value,dict) and att.value.get('kind')=='video'
        rows.append(Evidence(id=ident,text=text,origin='ocr',asset_id=asset,image_number=att.image_number,
                             start_ms=at_ms if timed else None,value={'language':language,'frame_sample':timed}))
        record.sections['image_text']=rows
        record.coverage['image_text']=Coverage(state='sampled',reason='OCR on the selected image or video frame')
        return record
    try:
        store.enrich(item['source'],item['native_id'],update)
    except ValueError:
        return {'status':'busy','reason':'item_changed_retry_if_needed'}
    return {'status':'ok','asset_id':asset,'evidence_id':ident,'snapshot_ref':store.item(ref,None)['snapshot_ref']}


def attach_file(store,ref,input_path,*,derived_from=None,span=None,vault_cap=None):
    """Owner-side import of one already authorized resource, copied into the media vault."""
    import os
    from .collect import EXTENSIONS, MEDIA_CAP, video_duration
    path=Path(input_path).expanduser()
    max_bytes=MEDIA_CAP if vault_cap is None else vault_cap
    suffix=path.suffix.lower()
    kind={**EXTENSIONS,'.pdf':'document','.txt':'document'}.get(suffix)
    if not kind or path.is_symlink() or not path.is_file():
        raise ValueError('expected one local audio, video, image, PDF or text file')
    size=path.stat().st_size
    if size<=0:
        raise ValueError('file is empty')
    if size>max_bytes:
        return {'status':'unsupported','reason':'media_vault_capacity_reached'}
    item=store.item(ref,None)
    if item['status']!='ok':
        return item
    vault=store.path.parent/'media-watch-assets'
    if vault.is_symlink():
        raise ValueError('media vault may not be a symlink')
    vault.mkdir(mode=0o700,exist_ok=True)
    with (vault/'.vault.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        with TemporaryDirectory(dir=vault,prefix='.import-') as folder:
            staged=Path(folder)/'asset'
            digest=hashlib.sha256()
            total=0
            with path.open('rb') as source,staged.open('xb') as output:
                while block:=source.read(1024*1024):
                    total+=len(block)
                    if total>max_bytes:
                        raise ValueError('file exceeds media capacity')
                    digest.update(block)
                    output.write(block)
            if total!=size:
                raise ValueError('input changed while copying')
            digest=digest.hexdigest()
            saved=vault/(digest+suffix)
            if saved.is_symlink():
                raise ValueError('asset may not be a symlink')
            if not saved.exists():
                used=sum(x.stat().st_size for x in vault.iterdir() if x.is_file() and not x.is_symlink())
                if used+total>max_bytes:
                    return {'status':'unsupported','reason':'media_vault_capacity_reached'}
                staged.replace(saved)
        token='file-'+digest
        value={'kind':kind,'local_path':str(saved),'sha256':digest,'bytes':size,'content_analyzed':False,
               'locally_supplied':True}
        if kind in ('audio','video'):
            value['duration_ms']=video_duration(saved)
        if derived_from:
            value.update(derived_from_asset_id=derived_from,source_window_ms=list(span))
        def append(record):
            rows=record.sections.setdefault('attachments',[])
            found=next((row for row in rows if row.id==token),None)
            if found is None:
                rows.append(Evidence(id=token,text=path.name[:300],origin='source',value=value))
                record.coverage['attachments']=Coverage(state='sampled',reason='retained files and observed references')
            return record
        result=store.enrich(item['source'],item['native_id'],append)
        os.utime(saved,None)
    return {'status':result['status'],'item_ref':ref,'evidence_id':token,'kind':kind,
            'path':str(saved),'duration_ms':value.get('duration_ms'),'bytes':size,
            'snapshot_ref':store.item(ref,None)['snapshot_ref']}


def extract_audio(store,ref,asset,start,seconds,*,vault_cap=None):
    """Compatibility entry point for clients using seconds."""
    return extract_audio_window(store,ref,asset,start*1000,seconds*1000,vault_cap=vault_cap)


def extract_audio_window(store,ref,asset,start_ms,duration_ms,*,vault_cap=None):
    from .collect import video_duration
    if not 0<=start_ms<=43_200_000 or not 1<=duration_ms<=600_000:
        return {'status':'invalid_window','reason':'invalid_audio_time_window'}
    found=store.page(ref,'attachments',None,1,None,asset)
    if found['status']!='ok':
        if not found.get('snapshot_ref'):
            return found
        return {'status':'asset_not_retained','evidence_id':asset,'reason':'unknown_asset'}
    value=found['items'][0].get('value') or {}
    if isinstance(value,dict) and value.get('kind') in ('video','audio'):
        _,reason=speech_assets(store,ref)
        if value.get('playback')=='prohibited' or reason=='author_download_disabled':
            return {'status':'asset_not_retained','evidence_id':asset,'reason':'author_download_disabled'}
        if value.get('playback')=='mse_blob' or reason=='browser_stream_requires_authorized_local_file':
            return {'status':'asset_not_retained','evidence_id':asset,
                    'reason':'browser_stream_requires_authorized_local_file'}
        if value.get('source_field')=='music_download_url':
            return {'status':'unsupported','evidence_id':asset,'reason':'soundtrack_is_not_program_audio'}
    vault=store.path.parent/'media-watch-assets'
    path=retained_path(vault,found['items'][0])
    if not path:
        return {'status':'asset_not_retained','evidence_id':asset,
                'reason':'local_file_missing' if isinstance(value,dict) and value.get('sha256') else 'reference_only'}
    if value.get('kind') not in ('video','audio') or path.suffix not in AV_FORMATS:
        return {'status':'unsupported','reason':'expected_retained_audio_or_video','evidence_id':asset}
    binary=shutil.which('ffmpeg')
    if not binary:
        return {'status':'unsupported','reason':'ffmpeg_not_found'}
    span=value.get('source_window_ms')
    derived=value.get('derived_from_asset_id')
    has_span=(isinstance(derived,str) and isinstance(span,list) and len(span)==2
              and all(type(x) is int for x in span) and 0<=span[0]<span[1])
    base=span[0] if has_span else 0
    source_asset=derived if has_span else asset
    with TemporaryDirectory(prefix='media-audio-') as folder:
        out=Path(folder)/'audio.mp3'
        try:
            with (vault/'.vault.lock').open('a') as lock:
                fcntl.flock(lock,fcntl.LOCK_SH)
                if not retained_path(vault,found['items'][0]):
                    return {'status':'asset_not_retained','evidence_id':asset,'reason':'local_file_missing'}
                total=video_duration(path)
                if total is None:
                    return {'status':'unsupported','reason':'asset_duration_unverified','evidence_id':asset}
                if has_span:
                    total=min(total,span[1]-base)
                if start_ms>=total:
                    return {'status':'window_out_of_range','asset_duration_ms':total,'evidence_id':asset}
                end=min(start_ms+duration_ms,total)
                # Identical sound from different source windows must carry distinct citation anchors.
                anchor=f'{ref}:{source_asset}:{base+start_ms}:{base+end}'
                run=subprocess.run([binary,'-nostdin','-v','error','-protocol_whitelist','file,pipe','-f',
                    AV_FORMATS[path.suffix],'-ss',f'{start_ms/1000:.3f}','-i',str(path),
                    '-t',f'{(end-start_ms)/1000:.3f}','-map','0:a:0','-vn','-ac','1','-ar','16000',
                    '-threads','1','-c:a','libmp3lame','-b:a','48k','-map_metadata','-1',
                    '-metadata',f'comment={anchor}',str(out)],
                    stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=45)
                if run.returncode:
                    return {'status':'failed','reason':'audio_track_missing' if b'matches no streams' in run.stderr
                            else 'audio_extraction_unavailable','evidence_id':asset}
            if not out.is_file() or video_duration(out) is None:
                return {'status':'failed','reason':'audio_extraction_empty','evidence_id':asset}
            result=attach_file(store,ref,out,derived_from=source_asset,span=(base+start_ms,base+end),vault_cap=vault_cap)
            if result['status']=='ok':
                return {**result,'asset_id':result['evidence_id'],'source_asset_id':source_asset,
                        'source_window_ms':[base+start_ms,base+end]}
            return result
        except (OSError,ValueError,subprocess.SubprocessError):
            return {'status':'failed','reason':'audio_extraction_unavailable'}


def purge_media(store,older_than_days):
    from .collect import EXTENSIONS
    if not 1<=older_than_days<=3650:
        raise ValueError('older-than must be between 1 and 3650 days')
    cutoff=time.time()-older_than_days*86400
    vault=store.path.parent/'media-watch-assets'
    if vault.is_symlink():
        raise ValueError('media vault may not be a symlink')
    total=count=0
    if vault.is_dir():
        with (vault/'.vault.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            for path in vault.iterdir():
                if (path.suffix not in {*EXTENSIONS,'.pdf','.txt'} or not FINGERPRINT.fullmatch(path.stem)
                        or path.is_symlink() or not path.is_file()):
                    continue
                meta=path.stat()
                if meta.st_mtime<cutoff:
                    path.unlink()
                    total+=meta.st_size
                    count+=1
    return {'status':'ok','removed_files':count,'removed_bytes':total,'older_than_days':older_than_days}


def document_excerpt(store,ref,asset,page):
    found=store.page(ref,'attachments',None,1,None,asset)
    if found['status']!='ok':
        return {'status':found['status']}
    value=found['items'][0].get('value') or {}
    if not isinstance(value,dict) or value.get('kind')!='document':
        return {'status':'unsupported','reason':'expected_retained_document'}
    path=Path(value.get('local_path') or '')
    digest=value.get('sha256')
    vault=store.path.parent/'media-watch-assets'
    if (path.suffix not in ('.txt','.pdf') or not isinstance(digest,str) or not re.fullmatch('[a-f0-9]{64}',digest)
            or asset!='file-'+digest or path!=vault/(digest+path.suffix) or path.is_symlink()
            or vault.is_symlink() or not path.is_file()):
        return {'status':'unsupported','reason':'expected_retained_document'}
    try:
        if path.suffix=='.txt':
            if page!=1:
                return {'status':'unsupported','reason':'plain_text_uses_page_1'}
            with path.open('rb') as stream:
                data=stream.read(24001)
        else:
            binary=shutil.which('pdftotext')
            if not binary:
                return {'status':'unsupported','reason':'pdftotext_not_installed'}
            with TemporaryDirectory(prefix='media-doc-') as folder:
                out=Path(folder)/'page.txt'
                subprocess.run([binary,'-f',str(page),'-l',str(page),str(path),str(out)],check=True,timeout=12,
                               stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                with out.open('rb') as stream:
                    data=stream.read(24001)
    except (OSError,subprocess.SubprocessError):
        return {'status':'failed','reason':'local_document_unreadable'}
    text=data[:24000].decode('utf-8','replace').strip()
    return {'status':'ok' if text else 'unverified_empty','item_ref':ref,'snapshot_ref':found['snapshot_ref'],
            'evidence_id':asset,'page':page,'excerpt':text,'truncated':len(data)>24000,'scope':'selected_document_page'}
