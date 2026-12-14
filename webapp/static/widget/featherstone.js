// Featherstone: your verse as an iPhone widget, for the free
// Scriptable app. Copy it from the app at /widget, which fills in the address:
const ADDRESS = "https://your-mac.your-tailnet.ts.net:8444";

// Choose what it shows in Featherstone: Settings > Verse widget. To make one
// widget different, touch and hold it, tap Edit Widget, and type letters, full,
// core, summary or ref under Parameter.
const SHOW = (args.widgetParameter || "").trim().toLowerCase();

const INK = Color.dynamic(new Color("#1C2230"), new Color("#E8EAEE"));
const MUTED = Color.dynamic(new Color("#5B6270"), new Color("#A2A9B5"));
const PAPER = Color.dynamic(new Color("#FFFFFF"), new Color("#171C25"));

// Today's verse, or the last one it got when your Mac can't be reached.
async function load() {
  const fm = FileManager.local();
  const file = fm.joinPath(fm.documentsDirectory(), "featherstone-verse-" + (SHOW.replace(/[^a-z]/g, "") || "saved") + ".json");
  try {
    const req = new Request(ADDRESS + "/widget.json?show=" + encodeURIComponent(SHOW));
    req.timeoutInterval = 10;
    const verse = await req.loadJSON();
    if (typeof verse.reference !== "string") throw new Error("unexpected answer");
    fm.writeString(file, JSON.stringify(verse));
    return verse;
  } catch (e) {
    return fm.fileExists(file) ? JSON.parse(fm.readString(file)) : null;
  }
}

function build(verse, family) {
  const w = new ListWidget();
  const lock = family.startsWith("accessory");
  const size = { small: 13, medium: 15, large: 19 }[family] || (lock ? 12 : 21);
  if (!lock) {
    w.backgroundColor = PAPER;
    const pad = family === "small" ? 12 : 16;
    w.setPadding(pad, pad, pad, pad);
  }
  w.refreshAfterDate = new Date(Date.now() + 30 * 60 * 1000);
  const title = verse ? verse.reference || "No verse yet" : "Can't reach Featherstone";
  const body = !verse ? "Check that Tailscale is connected."
    : !verse.reference ? "Start one from your Backlog."
    : verse.body;

  const ref = w.addText(title);
  ref.font = lock ? Font.boldSystemFont(13) : new Font("Georgia-Bold", size);
  ref.lineLimit = 1;
  ref.minimumScaleFactor = 0.6;
  if (!lock) ref.textColor = INK;
  w.addSpacer(lock ? 2 : family === "small" ? 5 : 8);

  const t = w.addText(body);
  t.font = lock ? Font.systemFont(size) : new Font("Georgia", size);
  t.minimumScaleFactor = 0.7;
  if (!lock) { t.textColor = verse ? INK : MUTED; w.addSpacer(); }
  if (verse && verse.reference) w.url = ADDRESS + "/memorize/" + verse.id;
  return w;
}

const widget = build(await load(), config.widgetFamily || "medium");
if (config.runsInWidget || config.runsInAccessoryWidget) Script.setWidget(widget);
else await widget.presentMedium();
Script.complete();
