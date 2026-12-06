"""Framework-neutral UI concept map shared by the PrimeVue and Mantine corpora.

Each concept carries the neutral words a developer types in an issue
("dialog", "data table", "toast") and the component slug that implements it
in each frontend library's vendored docs. ``scripts/fetch_skills.py`` derives
Mantine component aliases from it; the Mantine planner gets
``vocabulary_hint()`` so issue wording maps onto real Mantine components.

Standard library only: imported by the host-side fetch script and by the
runtime alike.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

SECTIONS = ("primevue", "mantine")


@dataclass(frozen=True)
class Concept:
    """One UI concept: neutral aliases plus the implementing slug per library."""

    name: str
    aliases: tuple[str, ...]
    primevue: str | None
    mantine: str | None
    mantine_name: str = ""
    note: str = ""


def _c(name: str, aliases: str, primevue: str | None, mantine: str | None,
       mantine_name: str = "", note: str = "") -> Concept:
    """Build a concept from a comma-separated alias string."""
    return Concept(name, tuple(a.strip() for a in aliases.split(",")), primevue, mantine,
                   mantine_name, note)


CONCEPTS: tuple[Concept, ...] = (
    _c("dialog", "dialog, modal, popup window", "dialog", "core-modal", "Modal"),
    _c("confirm", "confirm dialog, confirmation dialog, confirm modal", "confirmdialog",
       "x-modals", "modals.openConfirmModal (@mantine/modals)"),
    _c("toast", "toast, notification, snackbar", "toast", "x-notifications",
       "notifications.show (@mantine/notifications)"),
    _c("inline message", "message, alert, callout", "message", "core-alert", "Alert"),
    _c("dropdown", "dropdown, select, select box", "select", "core-select", "Select"),
    _c("multiselect", "multiselect, multi select, multi-select", "select", "core-multi-select",
       "MultiSelect", "PrimeVue 5 folded MultiSelect into Select"),
    _c("autocomplete", "autocomplete, auto complete, typeahead", "autocomplete",
       "core-autocomplete", "Autocomplete"),
    _c("datatable", "datatable, data table, data grid, crud table", "datatable",
       "nesti-crud-table", "Table + Pagination (Nesti CRUD table pattern)",
       "Mantine Table has no sort/paginate/select"),
    _c("pagination", "paginator, pagination, pager", "paginator", "core-pagination", "Pagination"),
    _c("date picker", "date picker, datepicker, calendar", "datepicker",
       "dates-date-picker-input", "DatePickerInput (@mantine/dates)"),
    _c("time picker", "time picker, timepicker", "datepicker", "dates-time-picker",
       "TimePicker (@mantine/dates)", "PrimeVue: DatePicker timeOnly"),
    _c("toggle switch", "toggle switch, toggleswitch, switch", "toggleswitch", "core-switch",
       "Switch"),
    _c("checkbox", "checkbox, check box", "checkbox", "core-checkbox", "Checkbox"),
    _c("radio", "radio button, radiobutton, radio group", "radiobutton", "core-radio",
       "Radio / Radio.Group"),
    _c("number input", "number input, numeric input, inputnumber", "inputnumber",
       "core-number-input", "NumberInput"),
    _c("text input", "text input, text field, inputtext", "inputtext", "core-text-input",
       "TextInput"),
    _c("textarea", "textarea, text area, multiline input", "textarea", "core-textarea",
       "Textarea"),
    _c("password", "password field, password input, inputpassword", "inputpassword",
       "core-password-input", "PasswordInput"),
    _c("color picker", "color picker, colorpicker, colour picker", "inputcolor",
       "core-color-input", "ColorInput"),
    _c("masked input", "input mask, inputmask, masked input", "mask", "core-mask-input",
       "MaskInput"),
    _c("tags input", "tags input, input tags, inputtags", "inputtags", "core-tags-input",
       "TagsInput"),
    _c("file upload", "file upload, fileupload, file input", "fileupload", "core-file-input",
       "FileInput", "x-dropzone not vendored"),
    _c("drawer", "drawer, side panel, sidebar panel, off-canvas", "drawer", "core-drawer",
       "Drawer"),
    _c("menu", "menu, panel menu, panelmenu, dropdown menu", "menu", "core-menu", "Menu"),
    _c("context menu", "context menu, contextmenu, right-click menu", "contextmenu", "core-menu",
       "Menu", "approximation"),
    _c("menubar", "menubar, menu bar", "menubar", "core-menubar", "Menubar"),
    _c("navbar", "navbar, navigation bar, app shell", None, "core-app-shell", "AppShell"),
    _c("tabs", "tabs, tab view, tabview", "tabs", "core-tabs", "Tabs"),
    _c("accordion", "accordion, collapsible sections", "accordion", "core-accordion",
       "Accordion"),
    _c("breadcrumb", "breadcrumb, breadcrumbs", "breadcrumb", "core-breadcrumbs", "Breadcrumbs"),
    _c("card", "card", "card", "core-card", "Card"),
    _c("tooltip", "tooltip", "tooltip", "core-tooltip", "Tooltip"),
    _c("popover", "popover, overlay panel, overlaypanel", "popover", "core-popover", "Popover"),
    _c("badge", "badge", "badge", "core-badge", "Badge"),
    _c("tag", "tag, pill", "tag", "core-pill", "Pill"),
    _c("progress bar", "progress bar, progressbar", "progressbar", "core-progress", "Progress"),
    _c("spinner", "spinner, loader, loading indicator, progress spinner", "progressspinner",
       "core-loader", "Loader"),
    _c("loading overlay", "block ui, blockui, loading overlay", "blockui",
       "core-loading-overlay", "LoadingOverlay"),
    _c("skeleton", "skeleton", "skeleton", "core-skeleton", "Skeleton"),
    _c("stepper", "stepper, wizard", "stepper", "core-stepper", "Stepper"),
    _c("timeline", "timeline", "timeline", "core-timeline", "Timeline"),
    _c("tree", "tree, tree view", "tree", "core-tree", "Tree"),
    _c("tree select", "tree select, treeselect", "treeselect", "core-tree-select", "TreeSelect"),
    _c("tree table", "tree table, treetable", "treetable", None, note="no Mantine equivalent"),
    _c("org chart", "org chart, orgchart, organization chart", "organizationchart", None,
       note="no Mantine equivalent"),
    _c("gallery", "gallery, galleria, image gallery, lightbox", "gallery", None,
       note="x-lightbox not vendored"),
    _c("image compare", "image compare, imagecompare, compare slider", "compare",
       "core-compare-slider", "CompareSlider"),
    _c("scroll area", "scroll panel, scrollpanel, scroll area", "scrollarea", "core-scroll-area",
       "ScrollArea"),
    _c("chart", "chart, bar chart, line chart, pie chart", "chart", None,
       note="@mantine/charts not vendored (needs recharts)"),
    _c("carousel", "carousel", "carousel", None, note="x-carousel not vendored"),
    _c("rating", "rating, star rating", "rating", "core-rating", "Rating"),
    _c("slider", "slider", "slider", "core-slider", "Slider"),
    _c("segmented", "select button, selectbutton, segmented control", "selectbutton",
       "core-segmented-control", "SegmentedControl"),
    _c("otp", "otp, one-time code, pin input, inputotp", "inputotp", "core-pin-input",
       "PinInput"),
    _c("split button", "split button, splitbutton", "splitbutton", None,
       note="Button.Group + Menu; no component"),
    _c("speed dial", "speed dial, speeddial", "speeddial", None, note="no Mantine equivalent"),
    _c("command palette", "command menu, commandmenu, command palette, spotlight",
       "commandmenu", None, note="x-spotlight not vendored"),
    _c("fieldset", "fieldset", "fieldset", "core-fieldset", "Fieldset"),
    _c("divider", "divider, separator", "divider", "core-divider", "Divider"),
    _c("avatar", "avatar", "avatar", "core-avatar", "Avatar"),
    _c("empty state", "empty state", None, "core-empty-state", "EmptyState"),
    _c("listbox", "listbox, list box", "listbox", None,
       note="no direct equivalent (Combobox)"),
    _c("pick list", "pick list, picklist", "picklist", None, note="no Mantine equivalent"),
    _c("order list", "order list, orderlist", "orderlist", None, note="no Mantine equivalent"),
)


def _slug(concept: Concept, section: str) -> str | None:
    """Return the concept's slug in ``section`` (``primevue`` or ``mantine``)."""
    if section not in SECTIONS:
        raise ValueError(f"unknown section {section!r}; expected one of {', '.join(SECTIONS)}")
    return getattr(concept, section)


def claimed(section: str) -> dict[str, str]:
    """Map every alias to its slug, for the concepts that have a slug in ``section``."""
    return {alias: slug
            for concept in CONCEPTS if (slug := _slug(concept, section))
            for alias in concept.aliases}


def aliases_for(section: str, slug: str) -> list[str]:
    """Return the aliases of every concept implemented by ``slug``, in table order."""
    result: list[str] = []
    for concept in CONCEPTS:
        if _slug(concept, section) == slug:
            result += [alias for alias in concept.aliases if alias not in result]
    return result


def vocabulary_hint() -> str:
    """Render the Mantine planner bullet mapping issue words onto Mantine components."""
    mapped = "; ".join(f"{'/'.join(c.aliases)} → {c.mantine_name}"
                       for c in CONCEPTS if c.mantine)
    missing = ", ".join(c.name for c in CONCEPTS if not c.mantine)
    return (f"- Issue vocabulary → Mantine: {mapped}. No Mantine component exists for: "
            f"{missing} — compose them from core components and say so under Constraints.")
