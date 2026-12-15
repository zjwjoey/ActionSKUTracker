"""Import only proven local originals, without modifying the original cache."""
from collections import Counter
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from ..images.assets import ImageManifest
from ..images.derivatives import ImageDerivativeService
from ..images.service import _resolve
from ..operations.file_pipeline import _digest
from ..operations.file_services import current_source
from .store import bind_images


def import_originals(cfg, old):
    source = current_source(cfg)
    image_cfg = cfg.get("images",{})
    root = Path(cfg["paths"]["images"])
    manifest = ImageManifest(_resolve(cfg,image_cfg.get("manifest_path"),root/"manifests/image_manifest.csv"))
    derivatives = ImageDerivativeService(_resolve(cfg,image_cfg.get("derivative_root"),root/"derivatives"))
    old = old.resolve(strict=True)
    original = ImageManifest(old/"manifests/image_manifest.csv")
    if not original.records or manifest.path.resolve()==original.path.resolve():
        raise ValueError("LITE_CACHE_NOT_ISOLATED")
    counts=Counter()
    for i,row in enumerate(source.records):
        if i and i%500==0:
            print("checked",i,dict(counts),flush=True)
        sku,url=row["sku"],row["image_url"]
        asset=original.records.get(sku)
        if not url or "web_placeholder_image_" in url.lower():
            counts["no_valid_url"]+=1
            continue
        local=manifest.records.get(sku)
        if local and local.available and local.source_image_url==url and Path(local.master_image_path).is_file() and _digest(Path(local.master_image_path))==local.master_hash:
            derivatives.ensure_excel_250(Path(local.master_image_path),sku)
            counts["local"]+=1
            continue
        if not asset or not asset.available or asset.source_image_url!=url:
            counts["unbound_url"]+=1
            continue
        path=old/"catalog_originals"/f"{sku}.webp"
        if not path.is_file() or path.resolve()!=path or not asset.source_hash or _digest(path)!=asset.source_hash:
            counts["missing_or_changed"]+=1
            continue
        try:
            with Image.open(path) as image:
                image.load()
                if (image.format!="WEBP" or image.size!=(int(asset.source_width),int(asset.source_height))
                        or ("A" in image.getbands() and image.getextrema()[-1][1]==0)):
                    counts["invalid"]+=1
                    continue
                asset.master_width,asset.master_height=image.size
            derivatives.ensure_excel_250(path,sku)
        except (OSError,UnidentifiedImageError,ValueError,TypeError):
            counts["invalid"]+=1
            continue
        asset.master_image_path=str(path)
        asset.master_hash=asset.source_hash
        asset.master_format="WEBP"
        asset.master_filesize=path.stat().st_size
        asset.derivative_status="PASS"
        manifest.upsert(asset)
        counts["imported"]+=1
    manifest.save()
    counts["bound"]=bind_images(cfg,source,manifest)
    return dict(counts)

