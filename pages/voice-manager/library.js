window.VoiceLibrary = function ({
  bridge,
  root,
  stopAudio,
  toast,
  switchView,
  loadTasks,
}) {
  const {
    escapeHtml: h,
    languageName,
    LANGUAGES,
    base64Blob,
    formatBytes,
  } = window.VoiceCommon;
  const $ = (s) => root.querySelector(s);
  const btn = (a, label, id = "", primary = false) =>
    '<button type="button" class="' +
    (primary ? "vl-accent" : "") +
    '" data-vl="' +
    a +
    '" data-index="' +
    id +
    '">' +
    label +
    "</button>";
  const title = (x) =>
    [
      x.character,
      x.voice,
      x.language === "auto" ? "自动" : languageName(x.language),
    ].join("  ·  ");
  const fail = (e) => toast(e.message || "操作失败，请稍后重试", "error");
  let lib,
    items = [],
    offset = 0,
    query = {},
    seq = 0,
    librarySeq = 0,
    playing = 0,
    busy = false,
    rank = [];
  root.innerHTML = `
 <div class="vl">
 <div class="vl-head"><h2>语音库</h2><div class="vl-tabs">${["台词检索", "收藏与快捷池", "资源检查"].map((label, i) => btn("tab", label, i)).join("")}</div></div>
 <div class="vl-player" hidden><div class="vl-track"><b data-playing></b><span data-position></span></div>
 <canvas height="64" width="960" aria-hidden="true"></canvas><audio controls preload="metadata"></audio>${btn("stop", "停止")}</div>
 <div data-pane>
 <form class="vl-search"><input type="search" name="q" placeholder="搜索台词、干员或语音标题" aria-label="搜索台词、干员或语音标题"><select aria-label="筛选语言" name="language"><option value="">全部语言</option>${LANGUAGES.map((x) => '<option value="' + h(x.code) + '">' + h(x.name) + "</option>").join("")}</select><button class="vl-accent">搜索</button></form>
 <div class="vl-bar" data-count role="status"></div><div data-matches></div>
 <div class="vl-actions" data-pages></div>
 </div>
 <div data-pane hidden>
 <div class="vl-bar"><span>收藏只保存语音索引，音频保留在本地。</span><div class="vl-actions">${btn("export", "导出收藏")}${btn("import", "导入收藏")}<input type="file" accept=".json" hidden></div></div>
 <div data-lists></div>
 </div>
 <div data-pane hidden>
 <section><h3>检查新增语音</h3><p>对照 PRTS 检查已下载的档案。补缺会下载缺失的语音，保留已有文件。</p><div class="vl-actions"><input data-target placeholder="干员名称，留空检查全部" aria-label="检查范围">${btn("check", "仅检查")}${btn("update", "增量补缺", "", true)}</div></section>
 <section><h3>重复录音</h3><p>按文件内容核对。多条台词可能共用同一段录音，检查不会删除文件。</p>${btn("duplicates", "开始查重")}<div data-duplicates role="status"></div></section>
 </div>
 <dialog><form method="dialog"><h3></h3><div data-form></div><p role="alert"></p><div class="vl-actions">${btn("close", "取消")}<button class="vl-accent">确认</button></div></form></dialog>
 </div>`;
  const dialog = $("dialog"),
    audio = $("audio"),
    canvas = $("canvas"),
    ctx = canvas.getContext("2d");
  let complete,
    peaks = [];
  function edit(label, html, callback) {
    $("dialog h3").textContent = label;
    $("[data-form]").innerHTML = html;
    $("[role=alert]").textContent = "";
    complete = callback;
    dialog.showModal();
  }
  $("dialog form").onsubmit = async (e) => {
    e.preventDefault();
    if (busy) return;
    busy = true;
    const form = e.currentTarget,
      fields = new FormData(form);
    form.inert = true;
    try {
      await complete(fields);
      dialog.close();
    } catch (err) {
      $("[role=alert]").textContent = err.message || "请检查内容后重试";
    } finally {
      busy = false;
      form.inert = false;
    }
  };
  dialog.oncancel = (e) => {
    if (busy) e.preventDefault();
  };
  const stop = () => {
    playing++;
    audio.onended = null;
    audio.onerror = null;
    audio.pause();
    if (audio.hasAttribute("src")) {
      URL.revokeObjectURL(audio.src);
      audio.removeAttribute("src");
      audio.load();
    }
    $(".vl-player").hidden = true;
    peaks = [];
    ctx.clearRect(0, 0, 960, 64);
  };
  audio.ontimeupdate = () => {
    const position = audio.currentTime / (audio.duration || 1);
    ctx.clearRect(0, 0, 960, 64);
    peaks.forEach((amp, i) => {
      const size = Math.max(2, amp * 62);
      ctx.fillStyle = i / peaks.length < position ? "#64e4cf" : "#758894";
      ctx.fillRect(i * 6, 32 - size / 2, 4, size);
    });
  };
  async function play(list, index = 0) {
    stopAudio();
    stop();
    const token = playing;
    if (index >= list.length) return;
    let x = list[index];
    $(".vl-player").hidden = false;
    $("[data-playing]").textContent = title(x);
    $("[data-position]").textContent = index + 1 + " / " + list.length;
    try {
      if (x.language === "auto") {
        const variants = (
          await bridge.apiGet("page/search", {
            character: x.character,
            voice: x.voice,
          })
        ).items;
        if (token !== playing) return;
        if (!variants.length) throw Error("这条语音尚未下载");
        x =
          rank
            .map((name) =>
              variants.find((v) => languageName(v.language) === name),
            )
            .find(Boolean) || variants[0];
      }
      const r = await bridge.apiGet("page/audio", {
        character: x.character,
        voice: x.voice,
        language: x.language,
      });
      const blob = await base64Blob(r.base64, r.mime);
      if (token !== playing) return;
      $("[data-playing]").textContent = title(x);
      audio.src = URL.createObjectURL(blob);
      audio.onended = () => {
        if (token === playing && index + 1 < list.length) play(list, index + 1);
      };
      await audio.play();
      if (token !== playing || !window.OfflineAudioContext) return;
      const pcm = (
        await new OfflineAudioContext(1, 1, 16000).decodeAudioData(
          await blob.arrayBuffer(),
        )
      ).getChannelData(0);
      if (token !== playing) return;
      peaks = Array(160).fill(0);
      for (let i = 0; i < pcm.length; i++) {
        const k = Math.floor((i * 160) / pcm.length);
        peaks[k] = Math.max(peaks[k], Math.abs(pcm[i]));
      }
      const max = Math.max(...peaks, 0.01);
      peaks = peaks.map((v) => Math.sqrt(v / max));
      audio.ontimeupdate();
    } catch (e) {
      if (token === playing && audio.paused) fail(e);
    }
  }
  function tab(index) {
    root
      .querySelectorAll("[data-pane]")
      .forEach((p, i) => (p.hidden = i !== index));
    root
      .querySelectorAll("[data-vl=tab]")
      .forEach((p, i) => p.setAttribute("aria-pressed", String(index === i)));
  }
  async function search(params = {}, start = 0) {
    const request = ++seq;
    query = params;
    offset = start;
    $("[data-count]").textContent = "正在检索本地语音…";
    $("[data-matches]").replaceChildren();
    $("[data-pages]").replaceChildren();
    try {
      const r = await bridge.apiGet("page/search", {
        ...params,
        offset,
        limit: 30,
      });
      if (request !== seq) return;
      items = r.items;
      $("[data-count]").innerHTML =
        "<span>" +
        h(
          params.voice ? params.character + " · " + params.voice + "  /  " : "",
        ) +
        r.total +
        " 条语音" +
        (items.length
          ? "　" + (offset + 1) + " – " + (offset + items.length)
          : "") +
        '</span><div class="vl-actions">' +
        (params.voice ? btn("back", "返回搜索") : "") +
        (items.length ? btn("all", "连播本页") : "") +
        "</div>";
      $("[data-matches]").innerHTML =
        items
          .map(
            (x, i) =>
              `<article style="--i:${Math.min(i, 8)}"><div><b>${h(x.character)}</b> <span>${h(x.voice)} · ${h(languageName(x.language))}</span><p>${h(x.text || "暂无台词文本")}</p></div><div class="vl-actions">${btn("play", "试听", i)}${params.voice ? "" : btn("compare", "多语对比", i)}${btn("add", "＋ 添加", i)}</div></article>`,
          )
          .join("") ||
        "<p>没有找到本地录音。可调整关键词，或前往任务页下载。</p>";
      $("[data-pages]").innerHTML =
        (offset ? btn("prev", "上一页") : "") +
        (r.total > offset + items.length ? btn("next", "下一页") : "");
    } catch (e) {
      if (request === seq)
        $("[data-count]").textContent = e.message || "检索失败，请重新搜索";
    }
  }
  function lists() {
    $("[data-lists]").innerHTML = ["playlists", "pools"]
      .map(
        (k) =>
          "<section><h3>" +
          (k === "pools" ? "快捷池" : "收藏列表") +
          " · " +
          lib[k].length +
          "</h3>" +
          (lib[k]
            .map((l, i) => {
              const id = k + "-" + i;
              return `<details><summary>${h(l.name || l.trigger)} <span>${l.items.length} 条　${l.mode ? h((l.mode === "cycle" ? "轮播" : "加权随机") + " · " + (l.scope || "全局")) : ""}</span></summary>
     <div class="vl-actions">${l.items.length ? btn("queue", "顺序播放", id) + btn("shuffle", "随机播放", id) : ""}${btn("edit", "编辑", id)}${btn("delete", "删除", id)}</div>
     ${l.items.map((x, j) => "<article><div>" + h(title(x)) + (l.mode ? "　权重 " + x.weight : "") + '</div><div class="vl-actions">' + btn("listen", "试听", id + "-" + j) + btn("remove", "移除", id + "-" + j) + "</div></article>").join("")}</details>`;
            })
            .join("") || "<p>在台词检索结果中点击「＋ 添加」即可创建。</p>") +
          "</section>",
      )
      .join("");
  }
  async function save(next) {
    lib = await bridge.apiPost("page/library", next);
    lists();
    toast("语音库已保存");
  }
  const options = (x = {}) =>
    `<label>名称或触发词<input name="name" value="${h(x.name || x.trigger || "")}" required></label><div data-pool><label>会话范围<input name="scope" value="${h(x.scope || "")}" placeholder="完整 SID，留空全局生效"></label><label>播放方式<select name="mode"><option value="random">加权随机</option><option value="cycle" ${x.mode === "cycle" ? "selected" : ""}>轮流播放</option></select></label></div>`;
  const weight = (v = 1) =>
    '<input name="weight" aria-label="权重" type="number" min="1" max="100" value="' +
    v +
    '" required>';
  $(".vl-search").onsubmit = (e) => {
    e.preventDefault();
    search(Object.fromEntries(new FormData(e.currentTarget)));
  };
  $("input[type=file]").onchange = async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (!file) return;
    try {
      if (file.size > 4 * 1024 * 1024) throw Error("收藏文件不能超过 4 MB");
      const imported = JSON.parse(await file.text());
      if (!Array.isArray(imported) || !imported.length)
        throw Error("请导入非空收藏数组");
      edit(
        "导入收藏",
        "追加 " + imported.length + " 个列表，名称冲突将取消导入。",
        () => save({ ...lib, playlists: [...lib.playlists, ...imported] }),
      );
    } catch (err) {
      fail(err);
    }
  };

  root.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-vl]");
    if (!b || busy) return;
    const { vl: a, index: id } = b.dataset;
    if (
      !lib &&
      [
        "import",
        "export",
        "edit",
        "delete",
        "remove",
        "shuffle",
        "queue",
        "listen",
      ].includes(a)
    )
      return toast("请先读取收藏列表", "error");
    const [k, i, j] = id.split("-"),
      list = lib?.[k]?.[i],
      x = items[Number(id)];
    try {
      if (a === "tab") tab(Number(id));
      if (a === "stop") stop();
      if (a === "close") dialog.close();
      if (a === "play") play([x]);
      if (a === "all") play(items);
      if (a === "listen") play([list.items[j]]);
      if (a === "queue" || a === "shuffle") {
        const q = [...list.items];
        if (a === "shuffle")
          for (let n = q.length - 1; n > 0; n--) {
            const t = Math.floor(Math.random() * (n + 1));
            [q[t], q[n]] = [q[n], q[t]];
          }
        play(q);
      }
      if (a === "next" || a === "prev" || a === "compare" || a === "back") {
        if (a === "compare") search({ character: x.character, voice: x.voice });
        else if (a === "back")
          search(Object.fromEntries(new FormData($(".vl-search"))));
        else search(query, offset + (a === "next" ? 30 : -30));
        $(".vl-search").scrollIntoView({ block: "nearest" });
      }
      if (a === "duplicates") {
        b.disabled = true;
        $("[data-duplicates]").textContent = "正在核对…";
        try {
          const r = await bridge.apiGet("page/duplicates");
          $("[data-duplicates]").innerHTML =
            "<h4>" +
            r.groups.length +
            " 组重复 · 约 " +
            formatBytes(r.reclaimableBytes) +
            "</h4>" +
            r.groups
              .map(
                (g) =>
                  "<p>" + g.items.map((o) => h(title(o))).join("<br>") + "</p>",
              )
              .join("");
        } catch (err) {
          $("[data-duplicates]").textContent = "查重失败，可重新执行。";
          throw err;
        } finally {
          b.disabled = false;
        }
      }
      if (a === "check" || a === "update") {
        const character = $("[data-target]").value.trim();
        edit(
          a === "check" ? "检查缺失语音" : "下载缺失语音",
          "范围为 " +
            h(character || "全部已下载的档案") +
            "，进度和结果可在任务页查看。",
          async () => {
            await bridge.apiPost("page/updates", {
              character,
              apply: a === "update",
            });
            switchView("tasks");
          },
        );
      }
      if (a === "import") $("input[type=file]").click();
      if (a === "export") {
        const link = document.createElement("a");
        link.download = "mrfz-playlists.json";
        link.href = URL.createObjectURL(
          new Blob([JSON.stringify(lib.playlists, null, 2)], {
            type: "application/json",
          }),
        );
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 30000);
      }
      if (a === "add") {
        if (!lib) throw Error("收藏读取失败，请重新进入语音库。");
        const choices =
          '<option value="binding">新建全局快捷绑定</option>' +
          ["playlists", "pools"]
            .map(
              (group) =>
                '<optgroup label="' +
                (group === "pools" ? "快捷池" : "收藏列表") +
                '"><option value="' +
                group +
                '-new">＋ 新建' +
                (group === "pools" ? "快捷池" : "收藏") +
                "</option>" +
                lib[group]
                  .map(
                    (l, n) =>
                      '<option value="' +
                      group +
                      "-" +
                      n +
                      '">' +
                      h(l.name || l.trigger + " · " + (l.scope || "全局")) +
                      "</option>",
                  )
                  .join("") +
                "</optgroup>",
            )
            .join("");
        edit(
          "添加语音",
          "<p>" +
            h(title(x)) +
            '</p><label>添加到<select name="destination">' +
            choices +
            "</select></label><div data-create>" +
            options() +
            "</div><label data-weight>权重" +
            weight() +
            "</label>",
          async (f) => {
            const next = structuredClone(lib);
            const [group, n] = f.get("destination").split("-"),
              pool = group === "pools";
            if (group === "binding") {
              await bridge.apiPost("page/bindings/save", {
                character: x.character,
                language: x.language,
                voice: x.voice,
                trigger: f.get("name"),
                createOnly: true,
              });
              toast("已添加快捷绑定");
              return;
            }
            const entry = {
              character: x.character,
              language: x.language,
              voice: x.voice,
            };
            if (pool) entry.weight = Number(f.get("weight"));
            if (n === "new")
              next[group].push({
                ...(pool
                  ? {
                      trigger: f.get("name"),
                      scope: f.get("scope"),
                      mode: f.get("mode"),
                    }
                  : { name: f.get("name") }),
                items: [entry],
              });
            else next[group][n].items.push(entry);
            await save(next);
          },
        );
        const dest = $("[name=destination]");
        dest.value = "playlists-new";
        dest.onchange = () => {
          const pool = dest.value.startsWith("pools"),
            create = dest.value.endsWith("new") || dest.value === "binding";
          $("[data-create]").hidden = !create;
          $("[name=name]").required = create;
          $("[data-pool]").hidden = !pool;
          $("[data-weight]").hidden = !pool;
          $("[name=weight]").disabled = !pool;
        };
        dest.onchange();
      }
      if (a === "edit") {
        edit(
          "编辑" + (list.mode ? "快捷池" : "收藏"),
          options(list) +
            (list.mode
              ? list.items
                  .map(
                    (o) =>
                      "<label>" +
                      h(title(o)) +
                      " · 权重" +
                      weight(o.weight) +
                      "</label>",
                  )
                  .join("")
              : ""),
          async (f) => {
            const next = structuredClone(lib),
              entry = next[k][i];
            if (list.mode) {
              Object.assign(entry, {
                trigger: f.get("name"),
                scope: f.get("scope"),
                mode: f.get("mode"),
              });
              const w = f.getAll("weight");
              entry.items.forEach((o, n) => (o.weight = Number(w[n])));
            } else entry.name = f.get("name");
            await save(next);
          },
        );
        $("[data-pool]").hidden = !list.mode;
      }
      if (a === "remove" || a === "delete") {
        const drop = a === "delete" || (list.mode && list.items.length === 1);
        edit(
          drop ? "删除整个列表" : "移除语音",
          h(drop ? list.name || list.trigger : title(list.items[j])) +
            "，本地录音将保留。",
          () => {
            const next = structuredClone(lib);
            if (drop) next[k].splice(i, 1);
            else next[k][i].items.splice(j, 1);
            return save(next);
          },
        );
      }
    } catch (err) {
      fail(err);
    }
  });
  document.querySelector("#task-list").addEventListener("click", async (e) => {
    const b = e.target.closest("[data-retry-task]");
    if (!b) return;
    try {
      b.disabled = true;
      await bridge.apiPost("page/task/retry", { id: b.dataset.retryTask });
      await loadTasks();
    } catch (err) {
      fail(err);
    } finally {
      b.disabled = false;
    }
  });
  window.addEventListener("pagehide", stop);
  tab(0);
  return {
    stop,
    async load() {
      if (busy) return;
      lib = null;
      const token = ++librarySeq,
        initial = seq;
      try {
        const [snapshot, config] = await Promise.all([
          bridge.apiGet("page/library"),
          bridge.apiGet("page/config"),
        ]);
        if (token !== librarySeq) return;
        lib = snapshot;
        rank = config.config.default_language_rank || [];
        lists();
      } catch (err) {
        if (token !== librarySeq) return;
        lib = null;
        $("[data-lists]").textContent = "收藏读取失败，请重新进入语音库。";
        fail(err);
      }
      if (token === librarySeq && initial === seq) await search(query, offset);
    },
  };
};
window.VoiceLibrary.taskDetails = (item) => {
  const h = window.VoiceCommon.escapeHtml;
  const rows = item.kind === "updates" ? item.result?.items : [];
  return (
    (rows?.length
      ? "<details><summary>查看 " +
        rows.length +
        " 个档案</summary>" +
        rows
          .map(
            (x) =>
              "<p>" +
              h(x.character) +
              " · 缺少 " +
              h(x.missing) +
              " · 下载 " +
              h(x.downloaded) +
              " · 失败 " +
              h(x.failed) +
              " · 未找到 " +
              h(x.notFound) +
              "</p>",
          )
          .join("") +
        "</details>"
      : "") +
    (item.retryable
      ? '<button type="button" class="vl-retry" data-retry-task="' +
        h(item.id) +
        '">重试任务</button>'
      : "")
  );
};
