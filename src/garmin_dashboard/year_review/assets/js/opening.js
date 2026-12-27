// --- Opening: every route near home, drawn in date order ---------------------

/** Find the busiest starting area and the box that most riding there stays inside. */
function busiestArea(outings) {
  const outdoors = outings.filter((activity) => activity.route.length);
  const cells = new Map();
  for (const { route } of outdoors) {
    const key = route[0][0].map((degrees) => Math.round(degrees * 10)).join();
    cells.set(key, (cells.get(key) ?? 0) + 1);
  }
  if (!cells.size) return { outdoors, routes: [], bounds: null };
  const [busiest] = [...cells].sort((a, b) => b[1] - a[1])[0];
  const home = busiest.split(",").map((tenths) => tenths / 10);
  const routes = outdoors.filter(({ route }) => metersBetween(route[0][0], home) < 40000);

  // Sample by distance, not by point, so twisty paths do not outweigh straight roads.
  const lons = [];
  const lats = [];
  for (const { route } of routes) {
    for (const piece of route) {
      for (let i = 1; i < piece.length; i++) {
        if (metersBetween(piece[i], home) > 50000) continue;
        for (let n = Math.ceil(metersBetween(piece[i - 1], piece[i]) / 250); n > 0; n--) {
          lons.push(piece[i][0]);
          lats.push(piece[i][1]);
        }
      }
    }
  }
  lons.sort((a, b) => a - b);
  lats.sort((a, b) => a - b);
  const at = (values, share) => values[Math.floor((values.length - 1) * share)];
  return {
    outdoors,
    routes,
    bounds: { west: at(lons, 0.03), east: at(lons, 0.97), south: at(lats, 0.03), north: at(lats, 0.97) },
  };
}

/** Pair each route with its place on the opening: one shared map, or a grid when they are far apart. */
function placeRoutes({ outdoors, routes, bounds }, box) {
  if (!bounds) return [];
  if (routes.length > outdoors.length / 2) {
    const project = projector(bounds, box);
    return routes.map((activity) => ({ activity, project }));
  }
  const columns = Math.ceil(Math.sqrt((outdoors.length * box.width) / box.height));
  const cell = { width: box.width / columns, height: box.height / Math.ceil(outdoors.length / columns) };
  const frames = outdoors.map(({ route }) => boundsOf(route));
  const span = Math.max(
    ...frames.map(({ west, east, south, north }) =>
      Math.max((((east - west) * Math.cos(radians(south))) / cell.width) * cell.height, north - south),
    ),
  );
  return outdoors.map((activity, i) => {
    const middle = { lon: (frames[i].west + frames[i].east) / 2, lat: (frames[i].south + frames[i].north) / 2 };
    const shared = { west: middle.lon, east: middle.lon, south: middle.lat - span / 2, north: middle.lat + span / 2 };
    const place = { x: box.x + (i % columns) * cell.width, y: box.y + Math.floor(i / columns) * cell.height };
    return { activity, project: projector(shared, { ...place, width: cell.width * 0.86, height: cell.height * 0.86 }) };
  });
}

const TRAIL_DAYS = 12; // How long, in days of the year, each route takes to draw while playing.

function createOpening() {
  const section = $("#opening");
  const [settled, live] = [$(".settled", section), $(".live", section)];
  const [settledInk, liveInk] = [settled.getContext("2d"), live.getContext("2d")];
  const [play, scrub, stamp] = [$(".play", section), $(".scrub", section), $(".scrub-date", section)];
  const areas = new Map([null, ...SPORTS].map((sport) => [sport, busiestArea(sport ? inSport(sport) : activities)]));
  let tracks = [];
  let frame = 0;
  let day = LAST_DAY;
  let palette = {};
  let fineness = 1;
  let labels = [];

  for (const sport of SPORTS) {
    $(".fields", section).append(html("div", { class: "field", "data-sport": sport }));
    const button = html(
      "button",
      { type: "button", class: "switch", "data-sport": sport, "aria-pressed": false },
      html("span", { class: "switch-name" }, LABEL[sport]),
      html("span", { class: "switch-hours" }, `${whole(data.totals[sport].hours)} h`),
      html("span", { class: "switch-back" }, "Show all sports"),
    );
    button.addEventListener("click", () => choose(chosen === sport ? null : sport));
    $(".switches", section).append(button);
  }
  scrub.max = LAST_DAY;

  /** Size each color field by hours, or let the chosen sport take over. */
  function layFields() {
    const { width, height } = $(".fields", section).getBoundingClientRect();
    const length = width < 700 ? height : width;
    const sliver = width < 700 ? 42 : Math.max(78, width * 0.074);
    const order = chosen ? [chosen, ...SPORTS.filter((sport) => sport !== chosen)] : SPORTS;
    const lead = order[0];
    const share = (sport) => {
      if (sport === lead) return length - sizeOf(order.slice(1));
      const byHours = (length * data.totals[sport].hours) / data.totals.all.hours;
      return chosen ? sliver : Math.max(byHours, width < 700 ? 34 : 60);
    };
    const sizeOf = (sports) => sum(sports, share);
    let at = 0;
    labels = [];
    for (const sport of order) {
      const size = share(sport);
      const button = $(`.switch[data-sport="${sport}"]`, section);
      button.classList.toggle("lead", sport === lead);
      const [name, hours, back] = [...button.children].map(wordsWidth);
      const inset = parseFloat(getComputedStyle(button).paddingLeft);
      labels.push(
        width < 700
          ? { x: inset, y: at + 12, right: inset + name + hours + back + 18, bottom: at + 34 }
          : { x: at + inset, y: 22, right: at + inset + Math.max(name, hours, back), bottom: back ? 98 : 70 },
      );
      for (const node of section.querySelectorAll(`[data-sport="${sport}"]`)) {
        node.style.setProperty("--at", `${at}px`);
        node.style.setProperty("--size", `${size}px`);
      }
      at += size;
    }
    section.style.setProperty("--main", `var(--${lead})`);
    section.style.setProperty("--others", `${sizeOf(order.slice(1))}px`);
    section.style.setProperty("--main-size", `${share(lead)}px`);
  }

  function measure() {
    const { width, height, left, top } = section.getBoundingClientRect();
    const density = Math.min(devicePixelRatio || 1, 2);
    const phone = width < 700;
    const at = (part) => {
      const node = $(part, section);
      const box = node.getBoundingClientRect();
      const wide = Math.max(...(node.children.length ? [...node.children] : [node]).map(wordsWidth));
      return { x: box.left - left, y: box.top - top, right: box.left - left + wide, bottom: box.bottom - top };
    };
    const [number, words, facts] = [at(".huge"), at(".unit"), at(".facts")];
    // On the poster, routes stop at the type instead of tangling with it.
    const gaps = palette.night
      ? []
      : [
          { ...number, right: phone ? Math.max(number.right, words.right) : number.right + 10 },
          { x: phone ? words.x : number.right, y: words.y, right: Math.max(words.right, facts.right) + 10, bottom: facts.bottom },
          ...labels,
        ];
    for (const ink of [settledInk, liveInk]) {
      ink.canvas.width = width * density;
      ink.canvas.height = height * density;
      ink.setTransform(density, 0, 0, density, 0, 0);
      if (!palette.night) {
        ink.beginPath();
        ink.rect(0, 0, width, height - 64);
        ink.clip();
      }
      for (const gap of gaps) {
        ink.beginPath();
        ink.rect(0, 0, width, height);
        ink.rect(gap.x - 14, gap.y - 12, gap.right - gap.x + 28, gap.bottom - gap.y + 24);
        ink.clip("evenodd");
      }
    }
    const box = phone
      ? { x: width * 0.08, y: 44, width: width * 0.84, height: number.y - 70 }
      : { x: width * 0.36, y: height * 0.03, width: width * 0.58, height: height * 0.8 };
    if (chosen && !phone) Object.assign(box, { x: width * 0.45, y: height * 0.05, width: width * 0.31, height: height * 0.76 });
    fineness = phone ? 0.6 : 1;
    tracks = placeRoutes(areas.get(chosen), box).map(({ activity, project }) => {
      let length = 0;
      const pieces = activity.route.map((piece) => {
        let previous = null;
        return piece.map((point) => {
          const [x, y] = project(point);
          if (previous) length += Math.hypot(x - previous.x, y - previous.y);
          previous = { x, y, at: length };
          return previous;
        });
      });
      return { activity, day: activity.day, pieces, length };
    });
  }

  function readPalette() {
    const styles = getComputedStyle(root);
    palette = { night: root.dataset.look === "night" };
    for (const name of ["ink", "paper", ...SPORTS]) palette[name] = styles.getPropertyValue(`--${name}`).trim();
    // Light adds up where routes repeat. A deeper glow keeps stacked amber gold instead of lime.
    palette.glow = Object.fromEntries(
      SPORTS.map((sport) => {
        const channels = palette[sport].match(/[\da-f]{2}/gi).map((hex) => Math.round((parseInt(hex, 16) / 255) ** 2.6 * 255));
        return [sport, `rgb(${channels})`];
      }),
    );
  }

  function trace(ink, track, share) {
    const limit = track.length * share;
    ink.beginPath();
    for (const piece of track.pieces) {
      if (piece[0].at > limit) break;
      ink.moveTo(piece[0].x, piece[0].y);
      for (let i = 1; i < piece.length; i++) {
        const [a, b] = [piece[i - 1], piece[i]];
        if (b.at > limit) {
          const part = (limit - a.at) / (b.at - a.at);
          ink.lineTo(a.x + (b.x - a.x) * part, a.y + (b.y - a.y) * part);
          break;
        }
        ink.lineTo(b.x, b.y);
      }
    }
  }

  /** Pen strokes as [width, opacity]: many thin routes build up tone, a few need to carry it alone. */
  function pens(highlighted) {
    const few = tracks.length < 20;
    if (palette.night) {
      if (highlighted) return [[12, 0.18], [5, 0.4], [2, 1]];
      if (few) return [[22, 0.05], [11, 0.12], [5, 0.3], [2, 1]];
      return [[24, 0.0018], [14, 0.0034], [7, 0.008], [3, 0.014], [1.2, tracks.length < 60 ? 0.6 : 0.4]];
    }
    if (highlighted) return [[7, 1]];
    return few ? [[4, 1]] : [[(tracks.length < 60 ? 2.2 : 1.5) / fineness ** 0.5, 0.62]];
  }

  function stroke(ink, track, share = 1, highlighted = false) {
    ink.lineJoin = "round";
    ink.lineCap = "round";
    ink.globalCompositeOperation = palette.night ? "lighter" : "source-over";
    trace(ink, track, share);
    const { sport } = track.activity;
    for (const [width, alpha] of pens(highlighted)) {
      ink.strokeStyle = !palette.night ? palette.ink : highlighted ? palette.paper : width > 2 ? palette.glow[sport] : palette[sport];
      ink.lineWidth = width * fineness;
      ink.globalAlpha = alpha;
      ink.stroke();
    }
    if (highlighted && !palette.night) {
      ink.strokeStyle = "#fff";
      ink.lineWidth = 3;
      ink.stroke();
    }
  }

  const wipe = (ink) => ink.clearRect(0, 0, ink.canvas.width, ink.canvas.height);
  const visible = () => tracks.filter((track) => !chosen || track.activity.sport === chosen);

  function show(until) {
    cancelAnimationFrame(frame);
    frame = 0;
    wipe(liveInk);
    wipe(settledInk);
    for (const track of visible()) if (track.day <= until) stroke(settledInk, track);
  }

  function run(from, milliseconds, onDay, onDone = () => {}) {
    show(from - 1);
    const queue = visible().filter((track) => track.day >= from);
    let drawing = [];
    const begun = performance.now();
    const tick = (now) => {
      const progress = Math.min(1, (now - begun) / milliseconds);
      const time = from + (LAST_DAY + TRAIL_DAYS - from) * progress;
      while (queue.length && queue[0].day <= time) drawing.push(queue.shift());
      wipe(liveInk);
      drawing = drawing.filter((track) => {
        const share = (time - track.day) / TRAIL_DAYS;
        stroke(share >= 1 ? settledInk : liveInk, track, Math.min(share, 1));
        return share < 1;
      });
      onDay(Math.min(LAST_DAY, Math.floor(time)));
      if (progress < 1) {
        frame = requestAnimationFrame(tick);
      } else {
        frame = 0;
        onDone();
      }
    };
    frame = requestAnimationFrame(tick);
  }

  function report(until) {
    day = until;
    const past = activities.filter((a) => a.day <= until && (!chosen || a.sport === chosen));
    const totals =
      until === LAST_DAY
        ? data.totals[chosen ?? "all"]
        : {
            distance: sum(past, (a) => a.distance),
            climb: sum(past, (a) => a.climb ?? 0),
            hours: sum(past, (a) => a.hours),
            count: past.length,
            days: new Set(past.map((a) => a.day)).size,
          };
    const huge = $(".huge", section);
    if (until === LAST_DAY) huge.style.minWidth = "";
    setHuge(section, whole(totals.distance));
    // Hold the final width, so the words beside it stay put while the number counts.
    if (until === LAST_DAY) huge.style.minWidth = `${huge.offsetWidth}px`;
    const fact = (value, words) => html("li", {}, html("b", {}, value), ` ${words}`);
    $(".facts", section).replaceChildren(
      fact(whole(totals.hours), "hours"),
      fact(whole(totals.climb), `${unit.elevation} climbed`),
      fact(whole(totals.count), "activities"),
      fact(whole(totals.days), "days out"),
    );
    scrub.value = until;
    scrub.setAttribute("aria-valuetext", longDate(until));
    stamp.textContent = longDate(until);
  }

  function stop() {
    show(day);
    play.textContent = "Play the year";
  }

  play.addEventListener("click", () => {
    if (play.textContent === "Stop") return stop();
    play.textContent = "Stop";
    const from = day >= LAST_DAY ? 0 : day;
    run(from, 10000 * (1 - from / LAST_DAY) + 800, report, () => {
      play.textContent = "Play the year";
    });
  });
  scrub.addEventListener("input", () => {
    play.textContent = "Play the year";
    report(Number(scrub.value));
    show(day);
  });

  function nearest(x, y) {
    let best = null;
    let reach = 14;
    for (const track of visible()) {
      if (track.day > day) continue;
      for (const piece of track.pieces) {
        for (let i = 1; i < piece.length; i++) {
          const [a, b] = [piece[i - 1], piece[i]];
          const [dx, dy] = [b.x - a.x, b.y - a.y];
          const along = clamp(0, ((x - a.x) * dx + (y - a.y) * dy) / (dx * dx + dy * dy || 1), 1);
          const away = Math.hypot(x - a.x - dx * along, y - a.y - dy * along);
          if (away < reach) [best, reach] = [track, away];
        }
      }
    }
    return best;
  }
  $(".switches", section).addEventListener("pointermove", (event) => {
    if (frame || event.pointerType !== "mouse") return;
    const box = section.getBoundingClientRect();
    const track = nearest(event.clientX - box.left, event.clientY - box.top);
    wipe(liveInk);
    if (!track) return hideTip();
    stroke(liveInk, track, 1, true);
    showTip({ x: event.clientX, y: event.clientY }, describe(track.activity));
  });
  $(".switches", section).addEventListener("pointerleave", () => {
    if (frame) return;
    wipe(liveInk);
    hideTip();
  });

  return {
    begin() {
      readPalette();
      layFields();
      report(LAST_DAY);
      measure();
      if (calm.matches) show(LAST_DAY);
      else run(0, 3600, () => {});
    },
    refresh() {
      readPalette();
      layFields();
      report(LAST_DAY);
      measure();
      show(LAST_DAY);
      play.textContent = "Play the year";
    },
    choose() {
      hideTip();
      layFields();
      report(LAST_DAY);
      measure();
      play.textContent = "Play the year";
      if (calm.matches) show(LAST_DAY);
      else run(0, 900, () => {});
    },
  };
}
