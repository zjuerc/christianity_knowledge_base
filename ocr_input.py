"""Read Workbench KB bundles. Markup conversion belongs to OCR Workbench."""
import copy
import hashlib
import json
import re
import uuid
from collections import Counter
from pathlib import Path

SCHEMA = "ocr-workbench.kb-input"
ROLES = {"body", "footnote", "footnote_marker", "running_header",
         "printed_page_number", "offpage_hidden", "structural_auxiliary"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp"}
DOCUMENT_FIELDS = ("source_format", "source_name", "source_sha256", "page_count", "corpus_relative_path")
PAGE_FIELDS = ("page_number", "pdf_page_number", "source_format", "original_text", "reader_text",
               "footnote_text", "review_flags", "native_locator")
BLOCK_FIELDS = ("block_number", "text_role", "text", "ocr_label", "bbox", "ocr_bbox", "ocr_bbox_units",
                "line_start", "line_end", "font_size_min", "font_size_max", "font_size_median",
                "font_names", "color_values", "has_colored_text", "classification_confidence",
                "classification_reasons", "cleaning_operations")
PROVENANCE_FIELDS = ("adapter_version", "raw_sha256", "image_sha256", "quality_warnings",
                     "human_verified", "effective_dtype", "effective_mode", "selected_role")
CONFIDENCE_FIELDS = ("content_tokens", "min_text_probability", "min_text_margin",
                     "mean_text_nll", "worst_window_nll")
LOCAL_PATH = re.compile(r"[a-z]:[/\\]|file://|\\\\|(?<![\w:/])/(?!/)\S|(?<!\w)//[^/]", re.IGNORECASE)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def child_path(root, relative):
    relative = Path(relative)
    target = (Path(root) / relative).resolve()
    if relative.is_absolute() or not target.is_relative_to(Path(root).resolve()):
        raise ValueError("OCR bundle contains a path outside its directory.")
    return target


def fields(data, names):
    return {name: data[name] for name in names if name in data}


def check_metadata(value):
    """Keep local paths out of structured OCR metadata. Source wording is separate."""
    if isinstance(value, str) and LOCAL_PATH.search(value):
        raise ValueError("OCR export contains a local path in metadata.")
    if isinstance(value, dict):
        for key, item in value.items():
            check_metadata(key)
            check_metadata(item)
    elif isinstance(value, list):
        for item in value:
            check_metadata(item)


def sanitized_bundle(document, pages):
    """Project the Workbench format onto the fields used by the KB."""
    document = fields(document, DOCUMENT_FIELDS)
    name = document["source_name"]
    if name in {"", ".", ".."} or any(separator in name for separator in ("/", "\\", ":")):
        raise ValueError("Expected an OCR source basename.")
    relative = document.get("corpus_relative_path")
    if relative and ("\\" in relative or ":" in relative or any(
            part in {"", ".", ".."} for part in relative.split("/"))):
        raise ValueError("Expected an OCR path relative to raw_documents.")
    check_metadata(document)
    clean_pages = []
    for page in pages:
        clean = fields(page, PAGE_FIELDS)
        check_metadata({key: value for key, value in clean.items()
                        if key not in {"original_text", "reader_text", "footnote_text"}})
        clean["footnote_refs"] = [fields(note, ("marker", "note_text")) for note in page.get("footnote_refs", [])]
        for note in clean["footnote_refs"]:
            check_metadata(note["marker"])
        clean["blocks"] = [fields(block, BLOCK_FIELDS) for block in page["blocks"]]
        for block in clean["blocks"]:
            check_metadata({key: value for key, value in block.items() if key != "text"})
        provenance = page["ocr_provenance"]
        retained = fields(provenance, PROVENANCE_FIELDS)
        retained["model"] = fields(provenance.get("model", {}), ("alias", "hf_id", "revision"))
        summary = provenance.get("confidence_summary")
        retained["confidence_summary"] = fields(summary, CONFIDENCE_FIELDS) if summary is not None else None
        check_metadata(retained)
        clean["ocr_provenance"] = retained
        clean_pages.append(clean)
    return {"document": document, "pages": clean_pages}


def validate_pages(document, pages):
    kind = document.get("source_format")
    count = document.get("page_count")
    if kind not in {"pdf", "image"} or type(count) is not int or count < 1:
        raise ValueError("Invalid OCR source format or page count.")
    if kind == "image" and count != 1:
        raise ValueError("Standalone image sources must contain one source unit.")
    seen = set()
    for page in pages:
        number = page.get("page_number")
        if type(number) is not int or not 1 <= number <= count or number in seen:
            raise ValueError("Invalid or duplicate OCR page mapping.")
        seen.add(number)
        if page.get("source_format") != kind or page.get("pdf_page_number") != (number if kind == "pdf" else None):
            raise ValueError("OCR native source locator mismatch.")
        if page.get("native_locator") != {"kind": kind, "page": number if kind == "pdf" else None}:
            raise ValueError("Invalid OCR native locator.")
        raw = page["original_text"]
        if digest(raw.encode("utf-8")) != page["ocr_provenance"]["raw_sha256"]:
            raise ValueError("OCR raw text fingerprint mismatch.")
        if page["ocr_provenance"].get("human_verified") is not False:
            raise ValueError("OCR input must retain its machine-generated provenance.")
        blocks = page["blocks"]
        for index, block in enumerate(blocks, 1):
            if block["text_role"] not in ROLES or block["block_number"] != index or not isinstance(block["text"], str):
                raise ValueError("Invalid OCR text role or block numbering.")
        body = "\n\n".join(b["text"] for b in blocks if b["text_role"] == "body" and b["text"])
        notes = "\n".join(b["text"] for b in blocks if b["text_role"] == "footnote" and b["text"])
        if body != page["reader_text"] or notes != page["footnote_text"]:
            raise ValueError("OCR blocks and serialized reading text disagree.")
    if not seen:
        raise ValueError("OCR bundle has no pages.")


def find_source(document, raw_root):
    raw_root = Path(raw_root).resolve()
    relative = document.get("corpus_relative_path")
    if relative:
        candidates = [child_path(raw_root, relative)]
    else:
        name = document["source_name"]
        if Path(name).name != name:
            raise ValueError("Expected an OCR source basename.")
        candidates = list(raw_root.rglob(name))
    matches = [p for p in candidates if p.resolve().is_relative_to(raw_root)
               and p.is_file() and file_hash(p) == document["source_sha256"]]
    if len(matches) != 1:
        raise ValueError("OCR original source missing, changed, or ambiguous in raw_documents: " + document["source_name"])
    path = matches[0].resolve()
    kind = document["source_format"]
    if kind == "pdf":
        from pypdf import PdfReader
        if path.suffix.lower() != ".pdf" or len(PdfReader(path).pages) != document["page_count"]:
            raise ValueError("OCR PDF page count mismatch.")
    elif path.suffix.lower() not in IMAGE_SUFFIXES:
        raise ValueError("Unsupported standalone image extension.")
    return path


def read_bundle(manifest_path, raw_root):
    manifest_path = Path(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") != SCHEMA or manifest.get("version") != 1:
        raise ValueError("Unsupported OCR Workbench KB bundle.")
    pages_path = child_path(manifest_path.parent, manifest["pages_file"])
    if file_hash(pages_path) != manifest["pages_sha256"]:
        raise ValueError("OCR pages fingerprint mismatch.")
    pages = [json.loads(line) for line in pages_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    document = manifest["document"]
    validate_pages(document, pages)
    if manifest["exported_pages"] != len(pages):
        raise ValueError("OCR exported page count mismatch.")
    bundle = sanitized_bundle(document, pages)
    return find_source(bundle["document"], raw_root), bundle


def read_managed_bundle(managed_dir, row):
    data = child_path(managed_dir, row["file"]).read_bytes()
    if digest(data) != row["sha256"]:
        raise ValueError("Managed OCR fingerprint mismatch.")
    bundle = json.loads(data)
    validate_pages(bundle["document"], bundle["pages"])
    return sanitized_bundle(bundle["document"], bundle["pages"])


def load_registered(raw_root, managed_dir):
    registry = Path(managed_dir) / "registry.json"
    if not registry.exists():
        return {}
    rows = json.loads(registry.read_text(encoding="utf-8"))
    if rows.get("version") != 1:
        raise ValueError("Unsupported managed OCR registry.")
    result = {}
    for row in rows["inputs"]:
        bundle = read_managed_bundle(managed_dir, row)
        path = find_source(bundle["document"], raw_root)
        if path in result:
            raise ValueError("Duplicate managed OCR source.")
        result[path] = bundle
    return result


def prepare_inputs(manifests, raw_root, managed_dir, persist=False):
    # Validate all supplied data before changing the managed registry.
    incoming = {}
    for manifest in manifests:
        path, bundle = read_bundle(manifest, raw_root)
        if path in incoming:
            previous = incoming[path]
            occupied = {p["page_number"] for p in previous["pages"]}
            if occupied & {p["page_number"] for p in bundle["pages"]}:
                raise ValueError("Overlapping OCR pages in supplied inputs.")
            previous["pages"].extend(bundle["pages"])
        else:
            incoming[path] = bundle
    # A changed source can be explicitly reimported; unrelated stale bindings fail.
    registry = Path(managed_dir) / "registry.json"
    if incoming and registry.exists():
        rows = json.loads(registry.read_text(encoding="utf-8"))
        if rows.get("version") != 1:
            raise ValueError("Unsupported managed OCR registry.")
        existing = {}
        for row in rows["inputs"]:
            bundle = read_managed_bundle(managed_dir, row)
            relative = bundle["document"].get("corpus_relative_path")
            path = child_path(raw_root, relative) if relative else find_source(bundle["document"], raw_root)
            if path not in incoming:
                path = find_source(bundle["document"], raw_root)
            if path in existing:
                raise ValueError("Duplicate managed OCR source.")
            existing[path] = bundle
    else:
        existing = load_registered(raw_root, managed_dir)
    for path, bundle in incoming.items():
        old = existing.get(path)
        pages = {} if not old or old["document"]["source_sha256"] != bundle["document"]["source_sha256"] else {p["page_number"]: p for p in old["pages"]}
        pages.update({p["page_number"]: p for p in bundle["pages"]})
        document = dict(bundle["document"])
        document["corpus_relative_path"] = path.relative_to(Path(raw_root).resolve()).as_posix()
        existing[path] = {"document": document, "pages": [pages[n] for n in sorted(pages)]}
    if persist and incoming:
        rows = []
        for path, bundle in sorted(existing.items()):
            data = canonical(bundle)
            checksum = digest(data)
            name = checksum + ".json"
            atomic_write(Path(managed_dir) / name, data)
            rows.append({"file": name, "sha256": checksum})
        atomic_write(registry, canonical({"version": 1, "inputs": rows}))
    return existing


def signature(bundle):
    return digest(canonical(bundle))


def materialize_page(page, source_id):
    """Assign KB identities and counts to already-converted Workbench data."""
    page = copy.deepcopy(page)
    number = page["page_number"]
    page_id = f"{source_id}_PAGE_{number:05d}"
    blocks = page.pop("blocks")
    for block in blocks:
        block.update(source_id=source_id, page_id=page_id, page_number=number,
                     block_id=f"{page_id}_BLOCK_{block['block_number']:02d}",
                     source_format=page["source_format"], native_locator=page["native_locator"])
    roles = Counter(b["text_role"] for b in blocks)
    auxiliary = "\n".join(b["text"] for b in blocks if b["text_role"] not in {"body", "footnote"} and b["text"])
    page.update(source_id=source_id, page_id=page_id,
                extraction_method="lightonocr_workbench", ocr_used=True, has_images=True,
                extraction_quality_status="review_recommended" if page["review_flags"] else "extracted",
                cleaned_text=page["original_text"], layout_role_counts=dict(sorted(roles.items())),
                layout_block_count=len(blocks), layout_unclassified_blocks=0,
                cleaning_operations=["workbench_kb_adapter"],
                auxiliary_text_sha256=digest(auxiliary.encode("utf-8")),
                printed_page_number=next((b["text"] for b in blocks if b["text_role"] == "printed_page_number" and b["text"]), None))
    for field in ("original_text", "cleaned_text", "reader_text", "footnote_text"):
        page[field + "_sha256"] = digest(page[field].encode("utf-8"))
    page.update(character_count=len(page["original_text"]), word_count=len(page["original_text"].split()),
                reader_word_count=len(page["reader_text"].split()), footnote_word_count=len(page["footnote_text"].split()))
    return page, blocks
