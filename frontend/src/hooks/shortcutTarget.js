const TEXT_TAGS = new Set(["INPUT", "TEXTAREA", "SELECT"]);
const ACTIVATE_ROLES = new Set(["button", "checkbox", "switch", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "option", "radio", "link"]);
const ARROW_ROLES = new Set(["slider", "spinbutton", "listbox", "option", "radio", "radiogroup", "menu", "menuitem", "menubar", "tab", "tablist", "combobox", "tree", "treeitem", "grid", "scrollbar"]);
const ARROWS = new Set(["ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight"]);

/**
 * Whether the focused element should handle [key] itself instead of the global player shortcuts:
 * typing in fields, Space/Enter on buttons and other activatable controls, arrows in selects,
 * sliders, menus and tab lists.
 */
export function focusedControlOwnsKey(target, key) {
  if (!target || typeof target !== "object") return false;
  const tag = String(target.tagName || "").toUpperCase();
  if (TEXT_TAGS.has(tag) || target.isContentEditable) return true;
  const role = (target.getAttribute?.("role") || "").toLowerCase();
  if ((key === " " || key === "Enter") && (tag === "BUTTON" || tag === "A" || tag === "SUMMARY" || ACTIVATE_ROLES.has(role))) return true;
  if (ARROWS.has(key)) {
    if (ARROW_ROLES.has(role)) return true;
    const group = target.closest?.("[role=radiogroup],[role=listbox],[role=menu],[role=menubar],[role=tablist],[role=slider],[role=grid],[role=tree]");
    if (group) return true;
  }
  return false;
}
