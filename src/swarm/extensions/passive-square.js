"use strict";

const {
  truncateToWidth,
  visibleWidth,
  wrapTextWithAnsi,
} = require("@earendil-works/pi-tui");

class PassiveSquareComponent {
  constructor(label, text, theme) {
    this.label = String(label || "message");
    this.text = String(text || "");
    this.theme = theme;
    this.expanded = false;
    this.labelWidth = 0;
  }

  invalidate() {}

  render(width) {
    if (width < 3) return [];
    const label = truncateToWidth(this.label, Math.max(1, width - 2), "");
    const plain = ` ${label} `;
    this.labelWidth = visibleWidth(plain);
    const lines = [this.theme.bg("customMessageBg", this.theme.fg("dim", plain))];
    if (!this.expanded) return lines;
    const detail = this.text.trim() || "No message text was available.";
    return [...lines, ...wrapTextWithAnsi(this.theme.fg("muted", detail), width)];
  }

  handleMouse(event) {
    if (event.type !== "click" || event.button !== "left" || event.y !== 0) return undefined;
    if (event.x < 0 || event.x >= this.labelWidth) return undefined;
    this.expanded = !this.expanded;
    return { handled: true, render: true };
  }
}

module.exports = { PassiveSquareComponent };
