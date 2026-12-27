"use strict";

const data = JSON.parse(document.getElementById("data").textContent);
const LABEL = { cycling: "Cycling", running: "Running", hiking: "Hiking", walking: "Walking" };
const SPORTS = Object.keys(LABEL).filter((sport) => data.totals[sport]);
const unit = data.units;
const root = document.documentElement;
const calm = matchMedia("(prefers-reduced-motion: reduce)");
const $ = (selector, within = document) => within.querySelector(selector);

// --- Dates and numbers -------------------------------------------------------

const DAY_MS = 864e5;
const NEW_YEAR = Date.UTC(data.year, 0, 1);
const dayOf = (iso) => (Date.parse(`${iso}T00:00:00Z`) - NEW_YEAR) / DAY_MS;
const LAST_DAY = dayOf(data.through);

const dateText = (options) => {
  const formatter = new Intl.DateTimeFormat("en-US", { ...options, timeZone: "UTC" });
  return (day) => formatter.format(NEW_YEAR + day * DAY_MS);
};
const longDate = dateText({ month: "long", day: "numeric" });
const shortDate = dateText({ month: "short", day: "numeric" });
const weekdayDate = dateText({ weekday: "long", month: "long", day: "numeric" });
const monthName = dateText({ month: "short" });
const monthStart = (month) => (Date.UTC(data.year, month, 1) - NEW_YEAR) / DAY_MS;

const numberText = (digits) => {
  const formatter = new Intl.NumberFormat("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  return (value) => formatter.format(value);
};
const whole = numberText(0);
const tenth = numberText(1);
const clock = (hours) => {
  const minutes = Math.round(hours * 60);
  return minutes < 60 ? `${minutes} min` : `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
};
const paceText = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
const clamp = (low, value, high) => Math.max(low, Math.min(high, value));
/** Large numerals size themselves by how many characters they hold. */
function setHuge(within, text) {
  const node = $(".huge", within);
  node.textContent = text;
  within.style.setProperty("--chars", Math.max(3, text.length));
  within.classList.toggle("has-comma", text.includes(","));
}
const sum = (items, of) => items.reduce((total, item) => total + of(item), 0);

// --- Elements ----------------------------------------------------------------

function build(node, attributes, children) {
  for (const [name, value] of Object.entries(attributes)) {
    if (value !== null && value !== undefined) node.setAttribute(name, value);
  }
  node.append(...children);
  return node;
}
const html = (tag, attributes = {}, ...children) => build(document.createElement(tag), attributes, children);
const svg = (tag, attributes = {}, ...children) =>
  build(document.createElementNS("http://www.w3.org/2000/svg", tag), attributes, children);
const canvasOf = (width, height, label) =>
  svg("svg", { width, height, viewBox: `0 0 ${width} ${height}`, role: "group", "aria-label": label });

/** Measure how wide the words themselves are, not the box they sit in. */
function wordsWidth(node) {
  const range = document.createRange();
  range.selectNodeContents(node);
  return range.getBoundingClientRect().width;
}

// --- Activities and routes ---------------------------------------------------

function decode(flat) {
  const points = [];
  let lon = 0;
  let lat = 0;
  for (let i = 0; i < flat.length; i += 2) {
    lon += flat[i];
    lat += flat[i + 1];
    points.push([lon / 1e5, lat / 1e5]);
  }
  return points;
}

const activities = data.activities.map((activity) => ({
  ...activity,
  day: dayOf(activity.date),
  route: activity.route.map(decode),
}));
const inSport = (sport) => activities.filter((activity) => activity.sport === sport);
let chosen = null; // The one sport to show in the opening and the calendar, or null for all.

const METERS_PER_DEGREE = 111195;
const radians = (degrees) => (degrees * Math.PI) / 180;
function metersBetween([lonA, latA], [lonB, latB]) {
  return Math.hypot((lonB - lonA) * Math.cos(radians(latA)), latB - latA) * METERS_PER_DEGREE;
}

function boundsOf(pieces) {
  const bounds = { west: Infinity, east: -Infinity, south: Infinity, north: -Infinity };
  for (const piece of pieces) {
    for (const [lon, lat] of piece) {
      bounds.west = Math.min(bounds.west, lon);
      bounds.east = Math.max(bounds.east, lon);
      bounds.south = Math.min(bounds.south, lat);
      bounds.north = Math.max(bounds.north, lat);
    }
  }
  return bounds;
}

/** Return a function that places [lon, lat] inside a box, keeping true proportions. */
function projector(bounds, box) {
  const squeeze = Math.cos(radians((bounds.south + bounds.north) / 2));
  const scale = Math.min(
    box.width / Math.max((bounds.east - bounds.west) * squeeze, 1e-6),
    box.height / Math.max(bounds.north - bounds.south, 1e-6),
  );
  const lonMid = (bounds.west + bounds.east) / 2;
  const latMid = (bounds.south + bounds.north) / 2;
  return ([lon, lat]) => [
    box.x + box.width / 2 + (lon - lonMid) * squeeze * scale,
    box.y + box.height / 2 - (lat - latMid) * scale,
  ];
}

const linePath = (points) => `M${points.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join("L")}`;
const routePath = (pieces, project) => pieces.map((piece) => linePath(piece.map(project))).join("");

// --- Tooltip and marks -------------------------------------------------------

const tip = $(".tip");

/** Show the tooltip above a point, or beside it when `at.beside` asks to keep the column clear. */
function showTip(at, { title, rows }) {
  const list = html("dl");
  for (const [name, value] of rows) list.append(html("dt", {}, name), html("dd", {}, value));
  tip.replaceChildren(html("strong", {}, title), list);
  tip.hidden = false;
  const { width, height } = tip.getBoundingClientRect();
  const beside = at.x + 22 + width < innerWidth - 12 ? at.x + 22 : at.x - width - 22;
  const left = clamp(12, at.beside ? beside : at.x - width / 2, innerWidth - width - 12);
  const above = at.y - height - 16;
  tip.style.transform = `translate(${left}px, ${above > 60 ? above : at.y + 20}px)`;
}
const hideTip = () => {
  tip.hidden = true;
};

function describe(activity) {
  const rows = [
    ["Date", shortDate(activity.day)],
    ["Distance", `${tenth(activity.distance)} ${unit.distance}`],
  ];
  if (activity.climb !== null) rows.push(["Climbing", `${whole(activity.climb)} ${unit.elevation}`]);
  rows.push(["Time", clock(activity.hours)]);
  if (activity.sport === "cycling" && activity.distance && activity.hours) {
    rows.push(["Speed", `${tenth(activity.distance / activity.hours)} ${unit.speed}`]);
  } else if (activity.sport === "running" && activity.pace) {
    rows.push(["Pace", `${paceText(activity.pace)} ${unit.pace}`]);
  }
  return { title: activity.title, rows };
}

/**
 * Give a chart one tab stop, arrow keys between marks, and a tooltip for each.
 * `step` is how far the up and down arrows move, for marks laid out in a grid.
 */
function listen(marks, { step = 1, onEnter = () => {}, onLeave = () => {} } = {}) {
  marks.forEach(({ node, about }, position) => {
    const { title, rows } = about();
    node.classList.add("mark");
    node.setAttribute("role", "img");
    node.setAttribute("aria-label", [title, ...rows.map(([name, value]) => `${name} ${value}`)].join(", "));
    node.setAttribute("tabindex", position ? -1 : 0);

    const show = (event) => {
      const box = node.getBoundingClientRect();
      const pointer = event.type.startsWith("pointer") || event.type === "click";
      showTip(pointer ? { x: event.clientX, y: event.clientY } : { x: box.left + box.width / 2, y: box.top }, about());
      onEnter(marks[position], position);
    };
    const hide = () => {
      hideTip();
      onLeave(marks[position], position);
    };
    node.addEventListener("pointerenter", (event) => event.pointerType === "mouse" && show(event));
    node.addEventListener("pointermove", (event) => event.pointerType === "mouse" && show(event));
    node.addEventListener("pointerleave", (event) => event.pointerType === "mouse" && hide());
    node.addEventListener("focus", (event) => node.matches(":focus-visible") && show(event));
    node.addEventListener("click", show);
    node.addEventListener("blur", hide);
    node.addEventListener("keydown", (event) => {
      const move = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: step, ArrowUp: -step }[event.key];
      if (!move) return;
      event.preventDefault();
      const next = marks[clamp(0, position + move, marks.length - 1)].node;
      node.setAttribute("tabindex", -1);
      next.setAttribute("tabindex", 0);
      next.focus();
    });
  });
}
addEventListener("scroll", hideTip, { passive: true });
addEventListener("keydown", (event) => event.key === "Escape" && hideTip());
