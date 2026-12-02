import base64
import hashlib
import html as html_lib
import json
import os
import re
import secrets
from pathlib import Path
from typing import Literal, Optional, Union
import ollama
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from pydantic import BaseModel, Field, model_validator

# ==============================================================================
# 1. STRICT, SELF-HEALING PYDANTIC SCHEMA & ATOMIC PATCHES
# ==============================================================================
MotifType = Literal["food", "people", "tech", "retail", "abstract"]
AccentColor = Literal["indigo", "emerald", "rose", "amber", "sky"]

# m-stash deployment powering auth for every generated app. The publishable
# key is safe in frontend code; never put a secret key here.
MSTASH_API_URL = os.environ.get("MSTASH_API_URL", "https://m-stash.com")
MSTASH_APP_KEY = os.environ.get("MSTASH_APP_KEY", "pk_6rbqagLrrUno3ralWhQzLtGKlJ9DdRMb")
ATLAS_LOCAL_IMAGE = "mongodb/mongodb-atlas-local:8.3"
IDENTIFIER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")


def validate_identifier(value: str, kind: str) -> None:
    # Identifiers are interpolated into Alpine expressions, URLs, and collection names.
    if not IDENTIFIER_PATTERN.fullmatch(value):
        raise ValueError(
            f"{kind} {value!r} must contain only ASCII letters, digits, underscores, "
            "and hyphens, and start with a letter or digit"
        )


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "_", value.strip().lower()).strip("_-")


def normalize_route(value: str) -> str:
    return value.strip().lstrip("/").replace(" ", "_").lower()


class BrandSpec(BaseModel):
    tagline: str = Field(default="Crafted with precision", description="Short 3-6 word brand slogan")
    motif: MotifType = Field(default="abstract", description="Visual domain motif for synthetic SVG logo & item art")
    badge_text: str = Field(default="EST. 2026", description="Short stamp or badge text")


class FieldSpec(BaseModel):
    name: str
    label: str
    input_type: Literal["text", "number", "date", "select"] = "text"
    options: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def clean_field(self) -> "FieldSpec":
        self.name = self.name.strip().lower().replace(" ", "_") or "item"
        validate_identifier(self.name, "Field name")
        if not self.label:
            self.label = self.name.replace("_", " ").title()
        if self.input_type == "select" and not self.options:
            self.options = ["Active", "Pending", "Completed"]
        return self


class PageSpec(BaseModel):
    route: str
    title: str
    type: Literal["dashboard", "crud"] = "crud"
    view: Literal["table", "kanban", "gallery"] = "gallery"
    entity: Optional[str] = None
    fields: list[FieldSpec] = Field(default_factory=list)
    sample_data: list[dict] = Field(default_factory=list)

    @model_validator(mode="after")
    def normalize_page(self) -> "PageSpec":
        # 1. Normalize route slug ("/ menu" -> "menu", "/" -> "home")
        cleaned_route = normalize_route(self.route)
        self.route = cleaned_route or slugify(self.title) or "home"
        validate_identifier(self.route, "Route")

        # 2. Auto-upgrade misclassified data pages to 'crud'
        if self.fields or self.sample_data:
            self.type = "crud"

        if self.type == "crud":
            if not self.entity:
                self.entity = self.route
            validate_identifier(self.entity, "Entity")

            # 3. Synthesize FieldSpecs if LLM populated sample_data but omitted fields
            if not self.fields and self.sample_data:
                sample_keys = [k for k in self.sample_data[0].keys() if not k.startswith("_")]
                self.fields = [
                    FieldSpec(name=k, label=k.replace("_", " ").title(), input_type="text")
                    for k in sample_keys
                ]

            # 4. Ensure every sample row has all declared field keys
            for row in self.sample_data:
                for f in self.fields:
                    row.setdefault(f.name, "")
        return self


class AppSpec(BaseModel):
    app_name: str
    accent_color: AccentColor = "indigo"
    brand: BrandSpec = Field(default_factory=BrandSpec)
    pages: list[PageSpec]

    @model_validator(mode="after")
    def ensure_valid_pages(self) -> "AppSpec":
        if not self.pages:
            self.pages = [
                PageSpec(
                    route="items",
                    title="Items",
                    type="crud",
                    view="gallery",
                    entity="items",
                    fields=[FieldSpec(name="name", label="Name", input_type="text")],
                    sample_data=[{"name": "Sample Item"}],
                )
            ]
        # Deduplicate routes while preserving order
        seen = set()
        unique_pages = []
        for p in self.pages:
            if p.route not in seen:
                seen.add(p.route)
                unique_pages.append(p)
        self.pages = unique_pages
        return self


# --- Surgical JSON Patch Ops ---
class UpdateBrandOp(BaseModel):
    op: Literal["update_brand"]
    app_name: Optional[str] = None
    accent_color: Optional[AccentColor] = None
    tagline: Optional[str] = None
    motif: Optional[MotifType] = None


class AddPageOp(BaseModel):
    op: Literal["add_page"]
    page: PageSpec


class RemovePageOp(BaseModel):
    op: Literal["remove_page"]
    route: str


class SetPageViewOp(BaseModel):
    op: Literal["set_page_view"]
    route: str
    view: Literal["table", "kanban", "gallery"]


class AddFieldOp(BaseModel):
    op: Literal["add_field"]
    route: str
    field: FieldSpec
    default_sample_value: str = ""


class RemoveFieldOp(BaseModel):
    op: Literal["remove_field"]
    route: str
    field_name: str


class AddSampleItemOp(BaseModel):
    op: Literal["add_sample_item"]
    route: str
    item: dict


PatchOp = Union[
    UpdateBrandOp,
    AddPageOp,
    RemovePageOp,
    SetPageViewOp,
    AddFieldOp,
    RemoveFieldOp,
    AddSampleItemOp,
]


class PatchPlan(BaseModel):
    operations: list[PatchOp]


# ==============================================================================
# 2. DETERMINISTIC SYNTHETIC SVG ASSET ENGINE (XML-Safe, Offline-Ready)
# ==============================================================================
PALETTES = {
    "indigo": ("#4f46e5", "#818cf8", "#eef2ff", "#1e1b4b"),
    "emerald": ("#059669", "#34d399", "#ecfdf5", "#064e3b"),
    "rose": ("#e11d48", "#fb7185", "#fff1f2", "#4c0519"),
    "amber": ("#d97706", "#fbbf24", "#fffbeb", "#451a03"),
    "sky": ("#0284c7", "#38bdf8", "#f0f9ff", "#0c4a6e"),
}


def _svg_to_data_uri(svg: str) -> str:
    encoded = base64.b64encode(svg.strip().encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def synthesize_logo_svg(app_name: str, accent: str, motif: str) -> str:
    primary, secondary, light, dark = PALETTES.get(accent, PALETTES["indigo"])
    raw_initials = "".join(w[0].upper() for w in app_name.split() if w)[:2] or "AP"
    initials = html_lib.escape(raw_initials)

    emblems = {
        "food": (
            f'<circle cx="32" cy="32" r="18" fill="{secondary}"/>'
            f'<circle cx="26" cy="27" r="3" fill="{dark}"/>'
            f'<circle cx="38" cy="29" r="3" fill="{dark}"/>'
            f'<circle cx="31" cy="39" r="3" fill="{dark}"/>'
        ),
        "people": (
            f'<circle cx="32" cy="24" r="8" fill="{light}"/>'
            f'<path d="M18 46c0-8 6-12 14-12s14 4 14 12" fill="{secondary}"/>'
        ),
        "tech": (
            f'<polygon points="32,12 48,22 48,42 32,52 16,42 16,22" fill="none" stroke="{light}" stroke-width="3"/>'
            f'<circle cx="32" cy="32" r="6" fill="{secondary}"/>'
        ),
        "retail": (
            f'<rect x="18" y="22" width="28" height="26" rx="4" fill="{light}"/>'
            f'<path d="M24 22v-4a8 8 0 0 1 16 0v4" fill="none" stroke="{secondary}" stroke-width="3"/>'
        ),
        "abstract": (
            f'<rect x="16" y="16" width="18" height="18" rx="4" fill="{light}"/>'
            f'<rect x="30" y="30" width="18" height="18" rx="9" fill="{secondary}"/>'
        ),
    }
    art = emblems.get(motif, emblems["abstract"])
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="40" height="40">
      <defs><linearGradient id="lg" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="{primary}"/><stop offset="100%" stop-color="{dark}"/></linearGradient></defs>
      <rect width="64" height="64" rx="16" fill="url(#lg)"/>
      {art}
      <text x="54" y="56" font-family="sans-serif" font-size="10" font-weight="bold" fill="{light}" text-anchor="end" opacity="0.85">{initials}</text>
    </svg>"""


def synthesize_item_artwork(title: str, subtitle: str, accent: str, motif: str) -> str:
    primary, secondary, light, dark = PALETTES.get(accent, PALETTES["indigo"])
    h = int(hashlib.md5(title.encode("utf-8")).hexdigest()[:8], 16)
    angle = (h % 60) - 30
    shift_x = (h % 24) - 12
    raw_mono = "".join(w[0].upper() for w in title.split() if w)[:2] or "IT"
    monogram = html_lib.escape(raw_mono)

    layers = {
        "food": f"""
          <circle cx="160" cy="95" r="58" fill="{light}" stroke="{secondary}" stroke-width="4"/>
          <circle cx="160" cy="95" r="46" fill="{secondary}" opacity="0.35"/>
          <circle cx="{145 + shift_x}" cy="82" r="7" fill="{primary}"/>
          <circle cx="{175 - shift_x}" cy="92" r="6" fill="{dark}"/>
          <circle cx="158" cy="{110 + (shift_x // 2)}" r="7" fill="{primary}"/>
        """,
        "people": f"""
          <circle cx="160" cy="74" r="26" fill="{light}"/>
          <path d="M112 155c0-26 21-42 48-42s48 16 48 42" fill="{secondary}"/>
          <text x="160" y="81" font-family="sans-serif" font-size="18" font-weight="bold" fill="{dark}" text-anchor="middle">{monogram}</text>
        """,
        "tech": f"""
          <g transform="rotate({angle} 160 95)">
            <rect x="115" y="50" width="90" height="90" rx="18" fill="none" stroke="{light}" stroke-width="3" opacity="0.7"/>
            <rect x="130" y="65" width="60" height="60" rx="12" fill="{secondary}" opacity="0.8"/>
          </g>
          <text x="160" y="101" font-family="monospace" font-size="18" font-weight="bold" fill="{dark}" text-anchor="middle">{monogram}</text>
        """,
        "retail": f"""
          <rect x="122" y="48" width="76" height="94" rx="12" fill="{light}"/>
          <circle cx="160" cy="95" r="24" fill="{secondary}"/>
          <text x="160" y="101" font-family="sans-serif" font-size="16" font-weight="bold" fill="{dark}" text-anchor="middle">{monogram}</text>
        """,
        "abstract": f"""
          <circle cx="{140 + shift_x}" cy="85" r="42" fill="{secondary}" opacity="0.75"/>
          <circle cx="{180 - shift_x}" cy="105" r="34" fill="{light}" opacity="0.85"/>
          <text x="160" y="101" font-family="sans-serif" font-size="20" font-weight="bold" fill="{dark}" text-anchor="middle">{monogram}</text>
        """,
    }
    graphic = layers.get(motif, layers["abstract"])
    trimmed_sub = (subtitle[:28] + "...") if len(subtitle) > 28 else subtitle
    safe_sub = html_lib.escape(trimmed_sub)

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180">
      <defs>
        <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stop-color="{primary}"/>
          <stop offset="100%" stop-color="{dark}"/>
        </linearGradient>
      </defs>
      <rect width="320" height="180" fill="url(#bg)"/>
      <circle cx="290" cy="25" r="65" fill="{secondary}" opacity="0.15"/>
      {graphic}
      <rect x="12" y="144" width="296" height="24" rx="6" fill="rgba(0,0,0,0.4)"/>
      <text x="22" y="160" font-family="sans-serif" font-size="11" fill="#ffffff" opacity="0.95">{safe_sub}</text>
    </svg>"""
    return _svg_to_data_uri(svg)


def enrich_spec_with_assets(spec: AppSpec) -> dict:
    """Computes deterministic SVG logos & item thumbnails without altering spec.json."""
    data = spec.model_dump()
    data["logo_svg"] = synthesize_logo_svg(spec.app_name, spec.accent_color, spec.brand.motif)
    data["favicon_uri"] = _svg_to_data_uri(data["logo_svg"])

    for page in data["pages"]:
        if page["type"] == "crud" and page["fields"]:
            first_field = page["fields"][0]["name"]
            second_field = page["fields"][1]["name"] if len(page["fields"]) > 1 else first_field
            for row in page["sample_data"]:
                title = str(row.get("visual_label") or row.get(first_field) or "Item")
                sub = str(row.get(second_field) or spec.app_name)
                row["_asset_uri"] = synthesize_item_artwork(title, sub, spec.accent_color, spec.brand.motif)
    return data


# ==============================================================================
# 3. TEMPLATE RENDERING (templates/app mirrors the generated dist/ layout)
# ==============================================================================
TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
APP_TEMPLATE_PREFIX = "app/"
TEMPLATE_SUFFIX = ".j2"
PREVIEW_TEMPLATE = "preview.html.j2"


def build_template_env(template_dir: Path = TEMPLATE_DIR) -> Environment:
    return Environment(
        loader=FileSystemLoader(template_dir),
        # A misspelled variable fails the build instead of rendering as "".
        undefined=StrictUndefined,
        keep_trailing_newline=True,
        # Only HTML output is escaped; YAML, Python, and JS templates render verbatim.
        autoescape=select_autoescape(enabled_extensions=("html.j2",), default=False),
    )


def render_app(context: dict, template_dir: Path = TEMPLATE_DIR) -> dict[str, str]:
    """Renders every template under templates/app/ to its dist-relative path.

    templates/app/mongo-init/seed.js.j2 becomes mongo-init/seed.js, so adding an
    output file only requires adding a template. Shared macros live outside app/.
    """
    env = build_template_env(template_dir)
    files = {}
    for name in env.list_templates(filter_func=lambda n: n.startswith(APP_TEMPLATE_PREFIX)):
        if not name.endswith(TEMPLATE_SUFFIX):
            raise ValueError(f"App template {name!r} must end with {TEMPLATE_SUFFIX!r}")
        output = name[len(APP_TEMPLATE_PREFIX):-len(TEMPLATE_SUFFIX)]
        files[output] = env.get_template(name).render(**context)
    if not files:
        raise FileNotFoundError(f"No app templates found in {template_dir / APP_TEMPLATE_PREFIX}")
    return files


def render_preview(context: dict, template_dir: Path = TEMPLATE_DIR) -> str:
    """Renders the standalone, script-free preview of the spec's sample data."""
    return build_template_env(template_dir).get_template(PREVIEW_TEMPLATE).render(**context)


# ==============================================================================
# 4. DETERMINISTIC PATCH APPLIER & COMPILER
# ==============================================================================
def apply_patches(spec: AppSpec, plan: PatchPlan) -> AppSpec:
    for op in plan.operations:
        if isinstance(op, UpdateBrandOp):
            if op.app_name:
                spec.app_name = op.app_name
            if op.accent_color:
                spec.accent_color = op.accent_color
            if op.tagline:
                spec.brand.tagline = op.tagline
            if op.motif:
                spec.brand.motif = op.motif

        elif isinstance(op, AddPageOp):
            spec.pages = [p for p in spec.pages if p.route != op.page.route]
            spec.pages.append(op.page)

        elif isinstance(op, RemovePageOp):
            target = normalize_route(op.route)
            spec.pages = [p for p in spec.pages if p.route != target]

        elif isinstance(op, SetPageViewOp):
            target = normalize_route(op.route)
            for p in spec.pages:
                if p.route == target:
                    p.view = op.view

        elif isinstance(op, AddFieldOp):
            target = normalize_route(op.route)
            for p in spec.pages:
                if p.route == target:
                    p.fields = [f for f in p.fields if f.name != op.field.name]
                    p.fields.append(op.field)
                    for row in p.sample_data:
                        row[op.field.name] = op.default_sample_value

        elif isinstance(op, RemoveFieldOp):
            target = normalize_route(op.route)
            for p in spec.pages:
                if p.route == target:
                    p.fields = [f for f in p.fields if f.name != op.field_name]
                    for row in p.sample_data:
                        row.pop(op.field_name, None)

        elif isinstance(op, AddSampleItemOp):
            target = normalize_route(op.route)
            for p in spec.pages:
                if p.route == target:
                    p.sample_data.append(op.item)

    return AppSpec.model_validate(spec.model_dump())


def build_render_context(spec: AppSpec) -> dict:
    """Derives everything the templates need from a spec, without touching disk."""
    db_name = re.sub(r"[^a-z0-9_]+", "_", spec.app_name.strip().lower()).strip("_")[:63] or "app"
    collections = {}
    for page in spec.pages:
        if page.type != "crud":
            continue
        if not page.entity:
            raise ValueError(f"CRUD page {page.route!r} has no collection name")
        collection = collections.setdefault(
            page.entity, {"name": page.entity, "sample_data": [], "search_fields": [], "fields": []}
        )
        collection["sample_data"].extend(page.sample_data)
        for field in page.fields:
            if field.name not in collection["fields"]:
                collection["fields"].append(field.name)
            if field.input_type in ("text", "select") and field.name not in collection["search_fields"]:
                collection["search_fields"].append(field.name)

    context = enrich_spec_with_assets(spec)
    frontend_data = {name: [] for name in collections}
    for page in context["pages"]:
        if page["type"] == "crud":
            frontend_data[page["entity"]].extend(page["sample_data"])
    context.update(
        db_name=db_name,
        collections=list(collections.values()),
        frontend_data=frontend_data,
        mstash_api_url=MSTASH_API_URL,
        mstash_app_key=MSTASH_APP_KEY,
        atlas_image=ATLAS_LOCAL_IMAGE,
        accent_dark=PALETTES[spec.accent_color][3],
        max_photo_bytes=2 * 1024 * 1024,
    )
    return context


def write_app(files: dict[str, str], dist: Path) -> None:
    for relative_path, content in files.items():
        target = dist / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def compile_app(spec: AppSpec, out_dir: str = "dist", out_spec: str = "spec.json"):
    context = build_render_context(spec)
    files = render_app(context)
    files["preview.html"] = render_preview(context)
    files["app-config.json"] = json.dumps(
        {"db_name": context["db_name"], "collections": context["collections"]}, indent=2
    )
    # Persist the spec only after every output renders, so a failed compile leaves it unchanged.
    Path(out_spec).write_text(spec.model_dump_json(indent=2), encoding="utf-8")
    dist = Path(out_dir)
    write_app(files, dist)
    # Generated once: rotating it would lock the app out of an initialized volume.
    env_file = dist / ".env"
    if not env_file.exists():
        env_file.write_text(f"MONGODB_ROOT_PASSWORD={secrets.token_urlsafe(24)}\n", encoding="utf-8")
        env_file.chmod(0o600)
    crud_count = sum(1 for p in spec.pages if p.type == "crud")
    print(f"Compiled '{spec.app_name}' [motif={spec.brand.motif}, crud_pages={crud_count}] -> {dist}/")
    print(f"Read-only preview: {dist / 'preview.html'} (refresh after changes)")


# ==============================================================================
# 5. INTERACTIVE CLI LOOP
# ==============================================================================
INITIAL_SYSTEM_PROMPT = """
You are an AppSpec JSON generator. Output valid JSON strictly following the schema.
Rules:
1. For pages that manage items, menu entries, orders, tasks, or records, set type="crud", define 3-4 fields, and include 4 realistic sample_data dicts matching those exact field names.
2. Only set type="dashboard" for the main overview/home page (at most 1 dashboard page).
3. Use identifiers (routes, entities, and field names) that start with an ASCII letter or digit and contain only ASCII letters, digits, underscores, and hyphens.
4. Pick the best matching brand.motif from: "food", "people", "tech", "retail", "abstract".
"""


def main(model: str = "llama3.2"):
    spec_path = Path("spec.json")
    history: list[AppSpec] = []

    if spec_path.exists():
        try:
            spec = AppSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
            print(f"Loaded '{spec.app_name}' from spec.json")
        except Exception as e:
            print(f"Existing spec.json is incompatible ({e}). Fix it or remove it to start fresh.")
            return
        compile_app(spec)
    else:
        prompt = input("Describe the app to build (or press Enter for Pizza Palace demo): ").strip()
        if not prompt:
            prompt = (
                "Build Pizza Palace, an artisan pizzeria app with a Dashboard page (type='dashboard') "
                "and a Menu page (type='crud', view='gallery', fields: name, ingredients, price, "
                "category: Classic/Specialty/Vegan) with 4 delicious sample pizzas."
            )
        print(f"Generating spec & synthetic assets with {model}...")
        res = ollama.chat(
            model=model,
            format=AppSpec.model_json_schema(),
            messages=[
                {"role": "system", "content": INITIAL_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
        )
        try:
            spec = AppSpec.model_validate_json(res["message"]["content"])
        except ValueError as e:
            print(f"The generated spec was invalid ({e}). Try again with a more specific description.")
            return
        compile_app(spec)

    print("\nCommands: type a refinement request, 'undo', 'reset', or 'exit'")
    while True:
        cmd = input("\n> ").strip()
        if not cmd:
            continue
        if cmd.lower() in ("exit", "quit"):
            break
        if cmd.lower() == "undo":
            if history:
                spec = history.pop()
                compile_app(spec)
            else:
                print("Nothing to undo.")
            continue
        if cmd.lower() == "reset":
            spec_path.unlink(missing_ok=True)
            print("Deleted spec.json. Restart script to generate a fresh app.")
            break

        try:
            res = ollama.chat(
                model=model,
                format=PatchPlan.model_json_schema(),
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a deterministic JSON spec patcher. Output ONLY minimal PatchPlan operations "
                            "to fulfill the user's request. Use exact route names from the Current Spec. "
                            "New identifiers must start with an ASCII letter or digit and contain only ASCII letters, "
                            "digits, underscores, and hyphens."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Current Spec:\n{spec.model_dump_json()}\n\nRefinement: {cmd}",
                    },
                ],
            )
            plan = PatchPlan.model_validate_json(res["message"]["content"])
            if not plan.operations:
                print("No changes matched. Try naming the exact page route (e.g. 'menu').")
                continue

            print("Planned changes:")
            print(json.dumps([op.model_dump(exclude_none=True) for op in plan.operations], indent=2))
            if input("Apply these changes? [y/N] ").strip().lower() not in ("y", "yes"):
                print("Changes not applied.")
                continue
            previous = spec.model_copy(deep=True)
            updated = apply_patches(spec.model_copy(deep=True), plan)
            compile_app(updated)
            history.append(previous)
            spec = updated
        except Exception as e:
            print(f"Patch skipped: {e}")


if __name__ == "__main__":
    main()
