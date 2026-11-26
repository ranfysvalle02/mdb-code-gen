import base64
import hashlib
import html as html_lib
import json
from pathlib import Path
from typing import Literal, Optional, Union
import ollama
from jinja2 import DictLoader, Environment
from pydantic import BaseModel, Field, model_validator

# ==============================================================================
# 1. STRICT, SELF-HEALING PYDANTIC SCHEMA & ATOMIC PATCHES
# ==============================================================================
MotifType = Literal["food", "people", "tech", "retail", "abstract"]
AccentColor = Literal["indigo", "emerald", "rose", "amber", "sky"]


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
        cleaned_route = self.route.strip().lstrip("/").replace(" ", "_").lower()
        self.route = cleaned_route or self.title.strip().lower().replace(" ", "_") or "home"

        # 2. Auto-upgrade misclassified data pages to 'crud'
        if self.fields or self.sample_data:
            self.type = "crud"

        if self.type == "crud":
            if not self.entity:
                self.entity = self.route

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
# 3. MODULAR JINJA TEMPLATES (Gallery Cards, Kanban, Table, Branded Header)
# ==============================================================================
TEMPLATES = {
    "components.j2": """
{% macro render_dashboard(page, all_pages, accent, brand) %}
<div class="bg-gradient-to-r from-{{ accent }}-600 to-{{ accent }}-800 text-white rounded-2xl p-6 mb-6 shadow-md flex items-center justify-between">
  <div>
    <span class="text-xs uppercase tracking-widest bg-white/20 px-2.5 py-1 rounded-full">{{ brand.badge_text }}</span>
    <h3 class="text-2xl font-bold mt-2">{{ brand.tagline }}</h3>
    <p class="text-white/80 text-sm mt-1">Live operational overview &amp; synthetic catalog</p>
  </div>
</div>
<div class="grid grid-cols-1 md:grid-cols-3 gap-4 mb-8">
  {% for p in all_pages if p.type == "crud" %}
  <div class="bg-white p-5 rounded-xl shadow-sm border border-slate-100 cursor-pointer hover:border-{{ accent }}-300 transition"
       @click="route = '{{ p.route }}'">
    <div class="text-sm text-slate-500">Total {{ p.title }}</div>
    <div class="text-3xl font-bold text-{{ accent }}-600 mt-1" x-text="(data['{{ p.entity }}'] || []).length"></div>
    <div class="text-xs text-{{ accent }}-600 mt-2 font-medium">View {{ p.title }} &rarr;</div>
  </div>
  {% endfor %}
</div>
{% endmacro %}

{% macro render_gallery(page, accent) %}
<div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-5">
  <template x-for="(item, idx) in (data['{{ page.entity }}'] || [])" :key="idx">
    <div class="bg-white rounded-2xl shadow-sm border border-slate-100 overflow-hidden flex flex-col hover:shadow-md transition">
      <img :src="item._asset_uri || fallbackArt(item['{{ page.fields[0].name if page.fields else 'name' }}'])"
           class="w-full h-40 object-cover bg-slate-100" alt="Item asset" />
      <div class="p-4 flex-1 flex flex-col justify-between">
        <div>
          {% for f in page.fields %}
            {% if loop.first %}
            <h3 class="font-bold text-lg text-slate-800" x-text="item['{{ f.name }}']"></h3>
            {% elif f.input_type == "select" %}
            <span class="inline-block mt-2 px-2.5 py-0.5 text-xs font-medium rounded-full bg-{{ accent }}-100 text-{{ accent }}-800"
                  x-text="item['{{ f.name }}']"></span>
            {% else %}
            <p class="text-sm text-slate-500 mt-1">
              <span class="font-medium text-slate-600">{{ f.label }}:</span>
              <span x-text="item['{{ f.name }}']"></span>
            </p>
            {% endif %}
          {% endfor %}
        </div>
        <div class="mt-4 pt-3 border-t flex justify-between items-center">
          <label class="text-xs text-{{ accent }}-600 hover:underline cursor-pointer font-medium">
            Upload Photo
            <input type="file" accept="image/*" class="hidden" @change="uploadPhoto($event, '{{ page.entity }}', idx)" />
          </label>
          <button @click="removeItem('{{ page.entity }}', idx)" class="text-red-500 text-xs hover:underline">Remove</button>
        </div>
      </div>
    </div>
  </template>
</div>
{% endmacro %}

{% macro render_table(page, accent) %}
<div class="bg-white rounded-xl shadow-sm border border-slate-100 overflow-hidden">
  <table class="w-full text-left border-collapse">
    <thead class="bg-slate-100 border-b text-sm text-slate-600">
      <tr>
        <th class="p-3.5 w-16">Asset</th>
        {% for f in page.fields %}<th class="p-3.5 font-semibold">{{ f.label }}</th>{% endfor %}
        <th class="p-3.5 text-right">Actions</th>
      </tr>
    </thead>
    <tbody>
      <template x-for="(item, idx) in (data['{{ page.entity }}'] || [])" :key="idx">
        <tr class="border-b hover:bg-slate-50">
          <td class="p-2.5">
            <img :src="item._asset_uri || fallbackArt(item['{{ page.fields[0].name if page.fields else 'name' }}'])"
                 class="w-12 h-8 rounded object-cover" alt="Thumbnail" />
          </td>
          {% for f in page.fields %}
          <td class="p-3.5">
            {% if f.input_type == "select" %}
            <span class="px-2.5 py-0.5 text-xs font-medium rounded-full bg-{{ accent }}-100 text-{{ accent }}-800"
                  x-text="item['{{ f.name }}']"></span>
            {% else %}
            <span x-text="item['{{ f.name }}']"></span>
            {% endif %}
          </td>
          {% endfor %}
          <td class="p-3.5 text-right">
            <button @click="removeItem('{{ page.entity }}', idx)" class="text-red-500 text-sm hover:underline">Delete</button>
          </td>
        </tr>
      </template>
    </tbody>
  </table>
</div>
{% endmacro %}

{% macro render_kanban(page, accent) %}
{% set status_field = (page.fields | selectattr("input_type", "equalto", "select") | first) %}
{% if not status_field %}
  {{ render_table(page, accent) }}
{% else %}
<div class="grid grid-cols-1 md:grid-cols-{{ status_field.options | length }} gap-4">
  {% for col in status_field.options %}
  <div class="bg-slate-100 p-4 rounded-xl min-h-[300px]">
    <h3 class="font-bold text-xs uppercase tracking-wider text-slate-500 mb-3">{{ col }}</h3>
    <div class="space-y-3">
      <template x-for="(item, idx) in (data['{{ page.entity }}'] || [])" :key="idx">
        <div x-show="item['{{ status_field.name }}'] === '{{ col }}'" class="bg-white rounded-xl shadow-sm border overflow-hidden">
          <img :src="item._asset_uri || fallbackArt(item['{{ page.fields[0].name if page.fields else 'name' }}'])"
               class="w-full h-24 object-cover" alt="Card art" />
          <div class="p-3">
            {% for f in page.fields if f.name != status_field.name %}
            <div class="{{ 'font-semibold text-slate-800' if loop.first else 'text-xs text-slate-500 mt-1' }}"
                 x-text="item['{{ f.name }}']"></div>
            {% endfor %}
            <div class="mt-2 pt-2 border-t flex justify-between items-center text-xs">
              <select x-model="item['{{ status_field.name }}']" @change="save()" class="border rounded px-1.5 py-0.5 bg-slate-50">
                {% for opt in status_field.options %}<option value="{{ opt }}">{{ opt }}</option>{% endfor %}
              </select>
              <button @click="removeItem('{{ page.entity }}', idx)" class="text-red-500 hover:underline">Delete</button>
            </div>
          </div>
        </div>
      </template>
    </div>
  </div>
  {% endfor %}
</div>
{% endif %}
{% endmacro %}
""",
    "base.html": """{% import "components.j2" as ui %}
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{{ app_name }} &mdash; {{ brand.tagline }}</title>
  <link rel="icon" type="image/svg+xml" href="{{ favicon_uri }}" />
  <script src="https://cdn.tailwindcss.com"></script>
  <script defer src="https://cdn.jsdelivr.net/npm/alpinejs@3.x.x/dist/cdn.min.js"></script>
</head>
<body class="bg-slate-50 text-slate-800 min-h-screen" x-data="appState()" x-init="init()">

  <nav class="bg-white border-b border-slate-200 px-6 py-3.5 flex items-center justify-between sticky top-0 z-10">
    <div class="flex items-center gap-3.5">
      <div class="shrink-0">{{ logo_svg | safe }}</div>
      <div>
        <h1 class="text-lg font-bold leading-tight text-slate-900">{{ app_name }}</h1>
        <p class="text-xs text-slate-400">{{ brand.tagline }}</p>
      </div>
      <div class="flex gap-1.5 ml-6">
        {% for page in pages %}
        <a href="#{{ page.route }}" @click="route = '{{ page.route }}'"
           :class="route === '{{ page.route }}' ? 'bg-{{ accent_color }}-600 text-white px-3.5 py-1.5 rounded-lg text-sm font-medium' : 'text-slate-600 hover:bg-slate-100 px-3.5 py-1.5 rounded-lg text-sm'">
          {{ page.title }}
        </a>
        {% endfor %}
      </div>
    </div>
    <button @click="resetData()" class="text-xs text-slate-500 hover:text-slate-800 border px-3 py-1.5 rounded-lg">
      Reset Demo
    </button>
  </nav>

  <main class="max-w-6xl mx-auto p-6">
    {% for page in pages %}
    <section x-show="route === '{{ page.route }}'" x-cloak>
      <div class="flex items-center justify-between mb-6">
        <h2 class="text-2xl font-bold">{{ page.title }}</h2>
        <span class="text-xs uppercase tracking-wider text-slate-400 bg-slate-200/70 px-2.5 py-1 rounded">
          {{ page.view if page.type == "crud" else "overview" }} view
        </span>
      </div>

      {% if page.type == "dashboard" %}
        {{ ui.render_dashboard(page, pages, accent_color, brand) }}
      {% elif page.type == "crud" %}
        <form @submit.prevent="addItem('{{ page.entity }}')" class="bg-white p-4 rounded-xl shadow-sm border border-slate-100 mb-6 flex flex-wrap gap-3">
          {% for f in page.fields %}
            {% if f.input_type == "select" %}
            <select x-model="forms['{{ page.entity }}']['{{ f.name }}']" required class="border rounded-lg px-3 py-2 bg-white text-sm">
              <option value="" disabled>{{ f.label }}</option>
              {% for opt in f.options %}<option value="{{ opt }}">{{ opt }}</option>{% endfor %}
            </select>
            {% else %}
            <input type="{{ f.input_type }}" step="any" placeholder="{{ f.label }}"
                   x-model="forms['{{ page.entity }}']['{{ f.name }}']" required
                   class="border rounded-lg px-3 py-2 flex-1 min-w-[140px] text-sm" />
            {% endif %}
          {% endfor %}
          <button type="submit" class="bg-{{ accent_color }}-600 text-white px-5 py-2 rounded-lg text-sm font-medium hover:opacity-90">
            + Create Item
          </button>
        </form>

        {% if page.view == "kanban" %}
          {{ ui.render_kanban(page, accent_color) }}
        {% elif page.view == "table" %}
          {{ ui.render_table(page, accent_color) }}
        {% else %}
          {{ ui.render_gallery(page, accent_color) }}
        {% endif %}
      {% endif %}
    </section>
    {% endfor %}
  </main>

  <script>
    const STORAGE_KEY = '{{ app_name | lower | replace(" ", "_") }}_assets_v2';
    const INITIAL_DATA = {
      {% for p in pages if p.type == "crud" %}"{{ p.entity }}": {{ p.sample_data | tojson }},{% endfor %}
    };

    function appState() {
      return {
        route: window.location.hash.replace('#', '') || '{{ pages[0].route }}',
        data: {},
        forms: {
          {% for p in pages if p.type == "crud" %}"{{ p.entity }}": { {% for f in p.fields %}"{{ f.name }}": "",{% endfor %} },{% endfor %}
        },
        init() {
          const saved = localStorage.getItem(STORAGE_KEY);
          const parsed = saved ? JSON.parse(saved) : {};
          // Merge INITIAL_DATA keys so newly patched pages never fail with undefined
          this.data = { ...structuredClone(INITIAL_DATA), ...parsed };
          for (const key of Object.keys(INITIAL_DATA)) {
            if (!Array.isArray(this.data[key]) || this.data[key].length === 0) {
              this.data[key] = structuredClone(INITIAL_DATA[key]);
            }
          }
        },
        save() {
          localStorage.setItem(STORAGE_KEY, JSON.stringify(this.data));
        },
        resetData() {
          localStorage.removeItem(STORAGE_KEY);
          this.data = structuredClone(INITIAL_DATA);
        },
        fallbackArt(label) {
          const text = encodeURIComponent((label || 'NEW').slice(0, 14).toUpperCase());
          const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180"><rect width="320" height="180" fill="#1e293b"/><text x="160" y="96" font-family="sans-serif" font-size="20" font-weight="bold" fill="#94a3b8" text-anchor="middle">${text}</text></svg>`;
          return 'data:image/svg+xml;utf8,' + svg;
        },
        uploadPhoto(event, entity, idx) {
          const file = event.target.files[0];
          if (!file) return;
          const reader = new FileReader();
          reader.onload = (e) => {
            this.data[entity][idx]._asset_uri = e.target.result;
            this.save();
          };
          reader.readAsDataURL(file);
        },
        addItem(entity) {
          const newItem = { ...this.forms[entity] };
          const firstVal = Object.values(newItem)[0] || 'Item';
          newItem._asset_uri = this.fallbackArt(String(firstVal));
          this.data[entity].push(newItem);
          Object.keys(this.forms[entity]).forEach(k => this.forms[entity][k] = "");
          this.save();
        },
        removeItem(entity, idx) {
          this.data[entity].splice(idx, 1);
          this.save();
        }
      };
    }
  </script>
</body>
</html>
"""
}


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
            target = op.route.strip().lstrip("/").lower()
            spec.pages = [p for p in spec.pages if p.route != target]

        elif isinstance(op, SetPageViewOp):
            target = op.route.strip().lstrip("/").lower()
            for p in spec.pages:
                if p.route == target:
                    p.view = op.view

        elif isinstance(op, AddFieldOp):
            target = op.route.strip().lstrip("/").lower()
            for p in spec.pages:
                if p.route == target:
                    p.fields = [f for f in p.fields if f.name != op.field.name]
                    p.fields.append(op.field)
                    for row in p.sample_data:
                        row[op.field.name] = op.default_sample_value

        elif isinstance(op, RemoveFieldOp):
            target = op.route.strip().lstrip("/").lower()
            for p in spec.pages:
                if p.route == target:
                    p.fields = [f for f in p.fields if f.name != op.field_name]
                    for row in p.sample_data:
                        row.pop(op.field_name, None)

        elif isinstance(op, AddSampleItemOp):
            target = op.route.strip().lstrip("/").lower()
            for p in spec.pages:
                if p.route == target:
                    p.sample_data.append(op.item)

    return AppSpec.model_validate(spec.model_dump())


def compile_app(spec: AppSpec, out_html: str = "index.html", out_spec: str = "spec.json"):
    Path(out_spec).write_text(spec.model_dump_json(indent=2), encoding="utf-8")
    render_context = enrich_spec_with_assets(spec)
    env = Environment(loader=DictLoader(TEMPLATES))
    html = env.get_template("base.html").render(**render_context)
    Path(out_html).write_text(html, encoding="utf-8")
    crud_count = sum(1 for p in spec.pages if p.type == "crud")
    print(f"Compiled '{spec.app_name}' [motif={spec.brand.motif}, crud_pages={crud_count}] -> {out_html}")


# ==============================================================================
# 5. INTERACTIVE CLI LOOP
# ==============================================================================
INITIAL_SYSTEM_PROMPT = """
You are an AppSpec JSON generator. Output valid JSON strictly following the schema.
Rules:
1. For pages that manage items, menu entries, orders, tasks, or records, set type="crud", define 3-4 fields, and include 4 realistic sample_data dicts matching those exact field names.
2. Only set type="dashboard" for the main overview/home page (at most 1 dashboard page).
3. Use clean lowercase route slugs without slashes (e.g., "dashboard", "menu", "orders").
4. Pick the best matching brand.motif from: "food", "people", "tech", "retail", "abstract".
"""


def main(model: str = "llama3.2"):
    spec_path = Path("spec.json")
    history: list[AppSpec] = []

    if spec_path.exists():
        try:
            spec = AppSpec.model_validate_json(spec_path.read_text(encoding="utf-8"))
            print(f"Loaded '{spec.app_name}' from spec.json")
            compile_app(spec)
        except Exception as e:
            print(f"Existing spec.json was incompatible ({e}). Starting fresh...")
            spec_path.unlink(missing_ok=True)
            return main(model=model)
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
        spec = AppSpec.model_validate_json(res["message"]["content"])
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
                            "to fulfill the user's request. Use exact route names from the Current Spec."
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

            history.append(spec.model_copy(deep=True))
            print("Applying:", [op.model_dump(exclude_none=True) for op in plan.operations])
            spec = apply_patches(spec, plan)
            compile_app(spec)
        except Exception as e:
            print(f"Patch skipped due to validation error: {e}")


if __name__ == "__main__":
    main()
