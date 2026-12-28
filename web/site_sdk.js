// window.site: what a page can do with the harness. Added to every HTML page
// the sites server serves; a page with its own server can load /_site.js itself.
//
//   await site.save("answers", {...})     keep an entry (sites-data/<site>/answers.jsonl)
//   await site.load("answers")            every entry so far: [{at, data}, ...]
//   await site.get("board")               one shared JSON document (sites-data/<site>/board.json)
//   await site.set("board", {...})        replace it (the agent can write it too)
//   const ai = await site.ai("guesser")          a sandboxed AI session; roles are in the site's ai.json (or haiku.json)
//   await ai.send("Clue: yellow fruit")          {tool: "guess", args: {text: "banana"}}
//     send(message, recap): recap is sent first if the session was lost and had to start again.
//     ai.session can be saved and given back: site.ai("guesser", {session, agent, model})
//     site.haiku(...) is kept as a backwards-compatible alias for site.ai(...).
//   await site.notify("Form submitted", {...})   wake the agent with a message
(() => {
  const name = location.pathname.split("/")[1];
  const call = async (path, body) => {
    const response = await fetch(`/${name}/${path}`, body === undefined ? {} : {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body),
    });
    if (!response.ok) throw Object.assign(new Error(`${path}: ${response.status} ${response.statusText}`), {status: response.status});
    return response.json();
  };
  const openAi = async (role, {session = null, agent = null, model = null} = {}) => {
    const move = async (message) => {
      const payload = {role, session: h.session, message};
      if (agent) payload.agent = agent;
      if (model) payload.model = model;
      const answer = await call("_ai", payload);
      h.session = answer.session;
      return {tool: answer.tool, args: answer.args};
    };
    const h = {session, send: async (message, recap = "") => {
      try { return await move(message); } catch (error) {
        if (!h.session || error.status !== 410) throw error;
        h.session = null;
        return move(recap ? `${recap}\n${message}` : message);
      }
    }};
    if (!session) await move();  // start it now, so the first answer is quick
    return h;
  };
  window.site = {
    name,
    save: (key, data) => call(`_data/${key}`, data ?? null),
    load: (key) => call(`_data/${key}`),
    get: (key) => call(`_state/${key}`),
    set: (key, value) => call(`_state/${key}`, value ?? null),
    ai: openAi,
    haiku: openAi,
    notify: (message, data) => call("_notify", {message, data}),
  };
})();
