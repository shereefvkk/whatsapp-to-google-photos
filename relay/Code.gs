// WhatsApp Cloud API webhook relay -> polled by the bot server.
//
// Deploy as a Web App: Execute as = Me, Who has access = Anyone.
// Meta's webhook verification (GET with hub.challenge) and message
// deliveries (POST) both land here; the bot polls ?action=poll&key=...
// every few seconds and drains the queue.
var VERIFY_TOKEN = "__VERIFY_TOKEN__";
var POLL_SECRET = "__POLL_SECRET__";
var QUEUE_KEY = "wa_queue_v1";

function doGet(e) {
  var p = (e && e.parameter) || {};
  if (p["hub.mode"] === "subscribe" && p["hub.verify_token"] === VERIFY_TOKEN) {
    return ContentService.createTextOutput(p["hub.challenge"] || "");
  }
  if (p.action === "poll" && p.key === POLL_SECRET) {
    var cache = CacheService.getScriptCache();
    var raw = cache.get(QUEUE_KEY) || "[]";
    cache.remove(QUEUE_KEY);
    return ContentService.createTextOutput(raw)
      .setMimeType(ContentService.MimeType.JSON);
  }
  return ContentService.createTextOutput("ok");
}

function doPost(e) {
  try {
    var cache = CacheService.getScriptCache();
    var raw = cache.get(QUEUE_KEY) || "[]";
    var q = JSON.parse(raw);
    q.push({ ts: new Date().getTime(), body: e.postData.contents });
    while (q.length > 50) q.shift();
    cache.put(QUEUE_KEY, JSON.stringify(q), 21600); // 6h
  } catch (err) {
    // never fail the webhook
  }
  return ContentService.createTextOutput("ok");
}
