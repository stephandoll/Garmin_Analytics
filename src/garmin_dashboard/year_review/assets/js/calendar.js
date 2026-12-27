// --- The year: one mark for every day ----------------------------------------

function drawDays() {
  const box = $("#year .days");
  const width = box.clientWidth;
  const tall = width < 700; // Phones turn the calendar on its side: months across, days down.
  const left = tall ? 26 : 52;
  const right = tall ? 0 : 92;
  const top = 28;
  const across = (width - left - right) / (tall ? 12 : 31);
  const down = tall ? 21 : clamp(38, across * 1.25, 60);
  const height = top + down * (tall ? 31 : 12) + (tall ? 30 : 8);
  const place = (day) => {
    const date = new Date(NEW_YEAR + day * DAY_MS);
    const [month, dayOfMonth] = [date.getUTCMonth(), date.getUTCDate() - 1];
    const [column, row] = tall ? [month, dayOfMonth] : [dayOfMonth, month];
    return { x: left + across * (column + 0.5), y: top + down * (row + 0.5), month };
  };
  const picture = canvasOf(width, height, "Every day of the year");
  const shown = activities.filter((activity) => !chosen || activity.sport === chosen);
  const byDay = new Map(shown.map((activity) => [activity.day, []]));
  for (const activity of shown) byDay.get(activity.day).push(activity);

  for (const date of [1, 5, 10, 15, 20, 25, 30]) {
    picture.append(
      tall
        ? svg("text", { class: "axis", x: 0, y: top + down * (date - 0.5) + 5 }, String(date))
        : svg("text", { class: "axis", x: left + across * (date - 0.5), y: 14, "text-anchor": "middle" }, String(date)),
    );
  }

  const scale = Math.min(across, down) * (tall ? 0.066 : 0.054);
  const circles = [];
  const marks = [];
  for (let day = 0; day <= LAST_DAY; day++) {
    const { x, y } = place(day);
    const done = byDay.get(day);
    if (!done) {
      picture.append(svg("circle", { class: "rest", cx: x, cy: y, r: tall ? 1.2 : 1.6 }));
      continue;
    }
    for (const sport of SPORTS) {
      const distance = sum(done.filter((a) => a.sport === sport), (a) => a.distance);
      if (distance) circles.push({ sport, x, y, r: Math.max(2.2, Math.sqrt(distance) * scale) });
    }
    marks.push({
      node: svg("g", {}, svg("rect", { class: "hit", x: x - across / 2, y: y - down / 2, width: across, height: down })),
      about: () => ({
        title: weekdayDate(day),
        rows: done.map((a) => [a.title, `${tenth(a.distance)} ${unit.distance}`]),
      }),
    });
  }
  // Small circles go on top, so a short walk still shows inside a long ride.
  for (const { sport, x, y, r } of circles.sort((a, b) => b.r - a.r)) {
    picture.append(svg("circle", { class: "lamp", "data-sport": sport, cx: x, cy: y, r }));
  }

  for (let month = 0; month < 12; month++) {
    const total = sum(shown.filter((a) => place(a.day).month === month), (a) => a.distance);
    const middle = tall ? left + across * (month + 0.5) : top + down * (month + 0.5);
    const name = monthName(monthStart(month));
    const label = total ? whole(total) : "";
    picture.append(
      ...(tall
        ? [
            svg("text", { x: middle, y: 14, "text-anchor": "middle" }, name.slice(0, 1)),
            svg("text", { class: "month-total", x: middle, y: height - 6, "text-anchor": "middle" }, label),
          ]
        : [
            svg("text", { x: 0, y: middle + 5 }, name),
            svg("text", { class: "month-total", x: width, y: middle + 9, "text-anchor": "end" }, label),
          ]),
    );
  }
  if (!tall) picture.append(svg("text", { class: "axis", x: width, y: 14, "text-anchor": "end" }, unit.distanceWord));

  // The streak and the bike tours explain the densest stretches.
  const spans = [];
  if (!chosen) {
    const [from, to] = [dayOf(data.streak.start), dayOf(data.streak.end)];
    if (to > from) spans.push({ from, to, side: 1, label: `${to - from + 1} days in a row` });
  }
  if (!chosen || chosen === "cycling") {
    for (const tour of data.tours) {
      spans.push({ from: dayOf(tour.start), to: dayOf(tour.end), side: -1, label: tour.title });
    }
  }
  for (const { from, to, side, label } of spans) {
    let start = from;
    for (let day = from; day <= to; day++) {
      if (day < to && place(day + 1).month === place(day).month) continue;
      const [a, b] = [place(start), place(day)];
      const line = tall
        ? { x1: a.x + side * across * 0.46, x2: a.x + side * across * 0.46, y1: a.y - down / 2 + 2, y2: b.y + down / 2 - 2 }
        : { x1: a.x - across / 2 + 3, x2: b.x + across / 2 - 3, y1: a.y + side * down * 0.5, y2: a.y + side * down * 0.5 };
      picture.append(svg("line", { class: "span", ...line }));
      if (day === to && !tall) {
        picture.append(svg("text", { class: "span-label", x: line.x2 + 8, y: line.y2 + 5 }, label));
      }
      start = day + 1;
    }
  }

  picture.append(...marks.map(({ node }) => node));
  box.replaceChildren(picture);
  listen(marks);
}
