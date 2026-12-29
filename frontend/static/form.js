// The form that they are filling in with Purti: its page with the present box marked, and that box
// again in large print. The file never leaves this page from here: it is drawn in the browser.
const main = document.querySelector("main");
const view = document.getElementById("form-view");
const sheet = document.getElementById("form-sheet");
const canvas = document.getElementById("form-page");
const picture = document.getElementById("form-picture");
const marker = document.getElementById("form-marker");
const card = document.getElementById("form-box");
const fileName = document.getElementById("form-file");

const NEAR = 600; // Letters between a question and its choices, or from one choice to the next.
// How unlikely a place is for a box, compared with others.
const [FRAGMENT, MISSING, BACKWARD, SAME] = [0.5, 1, 0.3, 1];
// In points, of which a page is some 600 wide.
const [ROW, COLUMN, FARTHEST] = [4, 20, 250];
const SHARPNESS = 2;

let paper = null; // The file shared last. A reload or a link leaves none, and then only the box shows.
let shown = null;
let drawing = Promise.resolve();

export function keepPaper(file, name = "") {
  paper?.pdf?.then((pdf) => pdf?.destroy()).catch(() => {});
  if (paper?.url) URL.revokeObjectURL(paper.url);
  paper = file ? { file, name } : null;
  canvas.hidden = picture.hidden = marker.hidden = true;
  delete canvas.dataset.page;
}

async function openPdf(file) {
  const pdfjs = await import("/vendor/pdf.min.mjs");
  pdfjs.GlobalWorkerOptions.workerSrc = "/vendor/pdf.worker.min.mjs";
  const pdf = await pdfjs.getDocument({ data: await file.arrayBuffer(), isEvalSupported: false }).promise;
  const pages = [];
  for (let number = 1; number <= pdf.numPages; number++) {
    const page = await pdf.getPage(number);
    pages.push({ page, ...lettersOf((await page.getTextContent()).items) });
  }
  return { pages, destroy: () => pdf.destroy() };
}

const LETTER = /[\p{L}\p{N}\p{M}]/u;
const lettersIn = (text) => [...text.normalize("NFKC").toLowerCase()].filter((c) => LETTER.test(c)).join("");

// Only the letters and digits of a page, and which piece of its text each of them comes from.
function lettersOf(items) {
  let letters = "";
  const from = [];
  const starts = new Set(); // Where a word begins, so that "name" is not found in "surname".
  for (const item of items) {
    let between = true;
    for (const c of (item.str ?? "").normalize("NFKC").toLowerCase()) {
      if (!LETTER.test(c)) {
        between = true;
        continue;
      }
      if (between) starts.add(letters.length);
      between = false;
      for (let i = 0; i < c.length; i++) from.push(item);
      letters += c;
    }
  }
  return { letters, from, starts };
}

// Everywhere that a box could be printed: its question, with the choices that follow it.
function placesOf(pages, { label, lines }) {
  const question = lettersIn(label);
  const wanted = lines.map(lettersIn).filter(Boolean);
  const places = [];
  let before = 0;
  for (const [index, { letters, from, starts }] of pages.entries()) {
    for (let at = letters.indexOf(question); question && at >= 0; at = letters.indexOf(question, at + 1)) {
      if (!starts.has(at)) continue;
      let end = at + question.length;
      // Words inside a longer line are seldom the question itself: "Date" is not "Date of birth".
      let cost = /\p{L}/u.test(letters[at - 1] ?? "") && from[at - 1] === from[at] ? FRAGMENT : 0;
      if (end < letters.length && from[end] === from[end - 1]) cost += FRAGMENT / 2;
      for (const line of wanted) {
        const next = letters.indexOf(line, end);
        if (next < 0 || next - end > NEAR) {
          cost += MISSING / wanted.length;
          continue;
        }
        end = next + line.length;
      }
      places.push({ index, pieces: from.slice(at, at + question.length), at: before + at, end: before + end, cost });
    }
    before += letters.length;
  }
  return places;
}

// The same words often come more than once. The boxes are in the order of the form, so the right
// places are those that together follow it best.
function findAll(pages, boxes) {
  const length = pages.reduce((sum, { letters }) => sum + letters.length, 1);
  let paths = [{ cost: 0, end: 0, at: -1, places: [] }];
  for (const box of boxes) {
    const places = placesOf(pages, box);
    if (!places.length) {
      paths.forEach((path) => path.places.push(null));
      continue;
    }
    paths = places.map((place) => {
      const ways = paths.map((path) => {
        const step = place.at - path.end;
        const move = place.at === path.at ? SAME : step < 0 ? BACKWARD - step / length : step / length;
        return { path, cost: path.cost + place.cost + move };
      });
      const best = ways.reduce((one, other) => (other.cost < one.cost ? other : one));
      return { cost: best.cost, at: place.at, end: place.end, places: [...best.path.places, place] };
    });
  }
  const { places } = paths.reduce((one, other) => (other.cost < one.cost ? other : one));
  return places.map((place, number) => {
    if (!place) return null;
    const others = places.filter((other) => other && other !== place && other.index === place.index);
    const pieces = new Set(place.pieces);
    for (const line of boxes[number].lines) {
      choiceOf(pages[place.index], lettersIn(line), place, others).forEach((piece) => pieces.add(piece));
    }
    return { index: place.index, pieces: [...pieces] };
  });
}

const spot = (pieces) => ({ x: pieces[0].transform[4], y: pieces[0].transform[5] }); // Up is more.

// A choice belongs to the nearest question above or before it, with no other question between them.
// The text of a PDF is often stored in another order than it is seen in, so this goes by position.
function choiceOf({ letters, from, starts }, line, place, others) {
  const question = spot(place.pieces);
  let best = [];
  let nearest = FARTHEST;
  for (let at = letters.indexOf(line); line && at >= 0; at = letters.indexOf(line, at + 1)) {
    const pieces = from.slice(at, at + line.length);
    const choice = spot(pieces);
    const down = question.y - choice.y;
    const across = choice.x - question.x;
    if (!starts.has(at) || down < -ROW || (down <= ROW && across < 0)) continue;
    const isBetween = others.some((other) => {
      const { x, y } = spot(other.pieces);
      if (other.pieces[0] === pieces[0]) return false;
      if (Math.abs(y - question.y) <= ROW) return x > question.x && choice.x >= x - ROW;
      return y < question.y && choice.y <= y + ROW && x >= question.x - COLUMN && x <= choice.x + COLUMN;
    });
    const distance = down + Math.abs(across) / 10;
    if (!isBetween && distance < nearest) [best, nearest] = [pieces, distance];
  }
  return best;
}

async function draw({ boxes, at }) {
  const { file } = paper;
  if (file.type.startsWith("image/")) {
    paper.url ??= URL.createObjectURL(file);
    picture.src = paper.url;
    picture.hidden = false;
    return;
  }
  paper.pdf ??= openPdf(file);
  const { pages } = await paper.pdf;
  if (boxes && paper.boxes !== JSON.stringify(boxes)) {
    paper.places = findAll(pages, boxes);
    paper.boxes = JSON.stringify(boxes);
  }
  const place = boxes && paper.places[at];
  // Without its place, a marker would mislead, so the page stays as it is.
  const index = place ? place.index : Number(canvas.dataset.page ?? 0);
  const { page } = pages[index];
  const width = sheet.clientWidth;
  const viewport = page.getViewport({ scale: width / page.getViewport({ scale: 1 }).width });
  if (canvas.dataset.page !== String(index) || canvas.dataset.width !== String(width)) {
    const large = page.getViewport({ scale: viewport.scale * SHARPNESS });
    [canvas.width, canvas.height] = [large.width, large.height];
    await page.render({ canvas, canvasContext: canvas.getContext("2d"), viewport: large }).promise;
    Object.assign(canvas.dataset, { page: index, width });
  }
  canvas.hidden = false;
  marker.hidden = !place;
  if (!place) return;
  const corners = place.pieces.flatMap(({ transform: [, , , , x, y], width: w, height: h }) => [
    viewport.convertToViewportPoint(x, y - h * 0.3),
    viewport.convertToViewportPoint(x + w, y + h),
  ]);
  const [xs, ys] = [0, 1].map((axis) => corners.map((corner) => corner[axis]));
  const [left, top] = [Math.min(...xs) - 6, Math.min(...ys) - 4];
  const [wide, high] = [Math.max(...xs) + 6 - left, Math.max(...ys) + 4 - top];
  Object.assign(marker.style, { left: `${left}px`, top: `${top}px`, width: `${wide}px`, height: `${high}px` });
  sheet.scrollTo({ top: top - Math.max(16, (sheet.clientHeight - high) / 2), behavior: "smooth" });
}

function make(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text) element.textContent = text;
  return element;
}

function enlarge(box) {
  card.hidden = !box;
  if (!box) return;
  card.replaceChildren(make("h3", "", box.number ? `${box.number}. ${box.label}` : box.label));
  if (box.which) card.append(make("p", "note", box.which));
  if (box.choices.length) {
    const list = make("ul", "choices");
    for (const choice of box.choices) {
      const line = make("li", "", choice);
      if (choice === box.tick) {
        line.className = "tick";
        line.append(make("strong", "", "Tick this"));
      }
      list.append(line);
    }
    card.append(list);
  }
  if (box.parts.length) {
    const list = make("ul", "lines");
    list.append(...box.parts.map((part) => make("li", "", part)));
    card.append(list);
  }
  card.append(make("p", "note", "This box, enlarged. You write on the paper yourself."));
}

function show(form) {
  const { open, box = null } = form;
  view.hidden = !open;
  main.classList.toggle("filling", open);
  shown = open ? form : null;
  if (!open) return;
  fileName.textContent = paper?.name || "Your form";
  enlarge(box);
  sheet.hidden = !paper;
  if (!paper) return;
  const drawn = paper;
  drawing = drawing
    .then(() => drawn === paper && draw(form))
    .catch((error) => {
      console.error("Could not draw the form:", error);
      sheet.hidden = true;
    });
}

document.addEventListener("purti:form", ({ detail }) => show(detail));
addEventListener("resize", () => shown && show(shown));
