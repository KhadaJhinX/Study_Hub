/* KJ云学习 —— 前端逻辑
   原生 JavaScript，零第三方依赖，所有图表手绘 SVG。 */
(function () {
  "use strict";

  var state = {
    data: null,
    view: "dashboard",
    refDate: todayISO(),
    seriesTask: null,
    series: null,
    week: null,
    weekStart: null,
    draft: null,
    auth: { protected: false, authed: true },
  };
  var draggedChip = null;

  /* ----------------------------------------------------------- 工具函数 */
  function $(sel, root) {
    return (root || document).querySelector(sel);
  }
  function $$(sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  }

  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function todayISO() {
    var d = new Date();
    var p = function (n) {
      return String(n).padStart(2, "0");
    };
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
  }

  function num(value, fallback) {
    var n = Number(value);
    return isFinite(n) ? n : fallback || 0;
  }

  function clone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  var toastTimer = null;
  var refreshTimer = null;

  /* 总览页每 5 秒轻量拉一次，让手机/电脑两端看到同一份实时数据。
     其他页面有输入框，不自动刷新以免打断编辑。 */
  var REFRESH_SECONDS = 5;

  function scheduleRefresh() {
    window.clearTimeout(refreshTimer);
    refreshTimer = window.setTimeout(function () {
      if (document.hidden || !state.data || state.view !== "dashboard") {
        scheduleRefresh();
        return;
      }
      api("/api/state?date=" + state.refDate)
        .then(function (data) {
          state.data = data;
          paint();
        })
        .catch(function () {
          /* 自动刷新失败时保持静默，避免打扰 */
        })
        .then(scheduleRefresh);
    }, REFRESH_SECONDS * 1000);
  }

  function toast(message, isError) {
    var box = $("#toast");
    box.textContent = message;
    box.className = "toast show" + (isError ? " err" : "");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      box.className = "toast";
    }, 2400);
  }

  /* ----------------------------------------------------------- 登录 / 注册 */
  var LOGIN_MODE = {
    setup: {
      title: "创建管理员账号",
      hint: "第一次使用，先给自己建一个账号",
      submit: "创建并进入",
      switch: "",
    },
    login: {
      title: "KJ云学习",
      hint: "登录后查看你的学习进度",
      submit: "登录",
      switch:
        '还没有账号？<a data-action="to-register">注册一个</a>' +
        '<span id="loginForgot"></span>',
    },
    register: {
      title: "注册账号",
      hint: "每人一份独立数据，互不影响",
      submit: "注册并进入",
      switch: '已有账号？<a data-action="to-login">去登录</a>',
    },
    forgot: {
      title: "找回密码",
      hint: "填写注册邮箱，收验证码后设置新密码",
      submit: "重置密码",
      switch: '想起来了？<a data-action="to-login">返回登录</a>',
    },
  };

  // 服务端邮件能力（启动时拉一次）
  var mailStatus = { smtp: false, register_verify: false, reset: false };

  function loadMailStatus() {
    return fetch("/api/auth/mail-status")
      .then(function (r) {
        return r.json();
      })
      .then(function (data) {
        mailStatus = data || mailStatus;
        applyLoginMode(state.loginMode || "login");
      })
      .catch(function () {
        /* 拉不到就按未开启处理，不影响登录 */
      });
  }

  function applyLoginMode(mode) {
    state.loginMode = mode;
    var meta = LOGIN_MODE[mode] || LOGIN_MODE.login;
    $("#loginTitle").textContent = meta.title;
    $("#loginHint").textContent = meta.hint;
    $("#loginSubmit").textContent = meta.submit;
    $("#loginSwitch").innerHTML = meta.switch;
    $("#loginPassword").setAttribute(
      "autocomplete",
      mode === "login" ? "current-password" : "new-password",
    );
    $("#loginPassword").setAttribute(
      "placeholder",
      mode === "forgot" ? "新密码" : "密码",
    );
    // 注册需要邮箱验证时显示邮箱与验证码；找回密码时必填邮箱与验证码
    var needEmail = mode === "forgot" || (mode === "register" && mailStatus.register_verify);
    var needCode = needEmail;
    $("#loginEmail").classList.toggle("hidden", !needEmail);
    $("#loginEmail").required = needEmail;
    $("#loginCodeRow").classList.toggle("hidden", !needCode);
    // 「忘记密码？」入口只在服务端开启找回时出现
    var forgotSlot = $("#loginForgot");
    if (forgotSlot) {
      forgotSlot.innerHTML = mailStatus.reset
        ? ' · <a data-action="to-forgot">忘记密码？</a>'
        : "";
    }
    $("#loginError").textContent = "";
  }

  function showLogin(mode) {
    state.auth = state.auth || {};
    applyLoginMode(mode || state.loginMode || "login");
    $("#loginMask").classList.remove("hidden");
    window.setTimeout(function () {
      ($("#loginUser").value ? $("#loginPassword") : $("#loginUser")).focus();
    }, 60);
  }

  function hideLogin() {
    $("#loginMask").classList.add("hidden");
  }

  function afterLogin(res) {
    state.auth = { authed: true, user: res.user, needs_setup: false };
    state.week = null;
    hideLogin();
    $("#loginPassword").value = "";
    loadState();
  }

  function submitLogin(event) {
    event.preventDefault();
    var username = $("#loginUser").value.trim();
    var password = $("#loginPassword").value;
    var email = $("#loginEmail").value.trim();
    var code = $("#loginCode").value.trim();
    var mode = state.loginMode || "login";
    if (mode === "forgot") {
      if (!email || email.indexOf("@") < 1) {
        $("#loginError").textContent = "请填写正确的邮箱地址";
        return;
      }
      if (!code) {
        $("#loginError").textContent = "请填写邮箱验证码";
        return;
      }
      if (password.length < 6) {
        $("#loginError").textContent = "新密码至少 6 位";
        return;
      }
      api("/api/auth/forgot", {
        method: "POST",
        body: { email: email, code: code, password: password },
      })
        .then(function (res) {
          $("#loginPassword").value = "";
          $("#loginCode").value = "";
          applyLoginMode("login");
          $("#loginError").textContent = "";
          toast(res.message || "密码已重置，请用新密码登录");
        })
        .catch(function (err) {
          $("#loginError").textContent = err.message;
        });
      return;
    }
    var path =
      mode === "setup"
        ? "/api/auth/setup"
        : mode === "register"
          ? "/api/auth/register"
          : "/api/auth/login";
    if (mode !== "login" && password.length < 6) {
      $("#loginError").textContent = "密码至少 6 位";
      return;
    }
    var payload = { username: username, password: password };
    if (mode === "register") {
      if (mailStatus.register_verify) {
        if (!email || email.indexOf("@") < 1) {
          $("#loginError").textContent = "请填写正确的邮箱地址";
          return;
        }
        if (!code) {
          $("#loginError").textContent = "请填写邮箱验证码";
          return;
        }
        payload.email = email;
        payload.code = code;
      } else if (email) {
        payload.email = email;
      }
    }
    api(path, {
      method: "POST",
      body: payload,
    })
      .then(afterLogin)
      .catch(function (err) {
        $("#loginError").textContent = err.message;
      });
  }

  /* 获取邮箱验证码（注册 / 找回密码共用） */
  function requestEmailCode() {
    var btn = $("#loginCodeBtn");
    var email = $("#loginEmail").value.trim();
    var purpose = (state.loginMode || "login") === "forgot" ? "reset" : "register";
    if (!email || email.indexOf("@") < 1) {
      $("#loginError").textContent = "请先填写正确的邮箱地址";
      $("#loginEmail").focus();
      return;
    }
    btn.disabled = true;
    var original = btn.textContent;
    btn.textContent = "发送中…";
    fetch("/api/auth/email-code", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ purpose: purpose, email: email }),
    })
      .then(function (r) {
        return r.json().catch(function () {
          return {};
        });
      })
      .then(function (data) {
        if (data.ok) {
          toast(data.message || "验证码已发送");
          var left = 60;
          btn.textContent = left + " 秒后重发";
          var timer = setInterval(function () {
            left -= 1;
            if (left <= 0) {
              clearInterval(timer);
              btn.disabled = false;
              btn.textContent = original;
            } else {
              btn.textContent = left + " 秒后重发";
            }
          }, 1000);
        } else {
          $("#loginError").textContent = data.error || "发送失败，请稍后再试";
          btn.disabled = false;
          btn.textContent = original;
        }
      })
      .catch(function () {
        $("#loginError").textContent = "网络异常，请稍后再试";
        btn.disabled = false;
        btn.textContent = original;
      });
  }

  function logout() {
    api("/api/auth/logout", { method: "POST" }).finally(function () {
      state.data = null;
      state.draft = null;
      state.week = null;
      applyLoginMode("login");
      $("#loginMask").classList.remove("hidden");
    });
  }

  /* ----------------------------------------------------------- 接口层 */
  function api(path, options) {
    options = options || {};
    var init = { method: options.method || "GET" };
    if (options.body !== undefined) {
      init.headers = { "Content-Type": "application/json" };
      init.body = JSON.stringify(options.body);
    }
    return fetch(path, init).then(function (res) {
      if (res.status === 401) {
        showLogin();
        throw new Error("未登录");
      }
      return res
        .json()
        .catch(function () {
          return {};
        })
        .then(function (data) {
          if (!res.ok || data.ok === false) {
            throw new Error(data.error || "请求失败 (" + res.status + ")");
          }
          return data;
        });
    });
  }

  function loadState() {
    return api("/api/state?date=" + state.refDate).then(function (data) {
      state.data = data;
      state.draft = clone(data.plan);
      paint();
    });
  }

  /* ----------------------------------------------------------- 视觉组件 */
  var STATUS = {
    ahead: ["ahead", "领先"],
    ontrack: ["ontrack", "正常"],
    behind: ["behind", "落后"],
    done: ["done", "已完成"],
    untimed: ["untimed", "无基准"],
  };
  var COLORS = {
    ahead: "var(--ahead)",
    ontrack: "var(--ontrack)",
    behind: "var(--behind)",
    done: "var(--accent-2)",
    untimed: "var(--untimed)",
  };

  function statusTag(item) {
    var info = STATUS[item.status] || ["untimed", "—"];
    return '<span class="tag ' + info[0] + '">' + info[1] + "</span>";
  }

  function ring(percent, color) {
    var r = 34,
      c = 2 * Math.PI * r;
    var p = Math.max(0, Math.min(num(percent), 100));
    var off = c * (1 - p / 100);
    return (
      '<div class="ring"><svg viewBox="0 0 84 84">' +
      '<circle class="bg" cx="42" cy="42" r="' +
      r +
      '" fill="none" stroke-width="8"/>' +
      '<circle cx="42" cy="42" r="' +
      r +
      '" fill="none" stroke-width="8" ' +
      'style="stroke:' +
      color +
      ';transition:stroke-dashoffset .5s" ' +
      'stroke-dasharray="' +
      c.toFixed(1) +
      '" stroke-dashoffset="' +
      off.toFixed(1) +
      '"/>' +
      "</svg></div>"
    );
  }

  function taskCard(t) {
    var color = COLORS[t.status] || "var(--accent)";
    var diffCls = t.diff > 0 ? "pos" : t.diff < 0 ? "neg" : "";
    var extra = [];
    extra.push(
      '<span>相差进度 <b class="' +
        diffCls +
        '">' +
        (t.diff > 0 ? "+" : "") +
        t.diff +
        "</b></span>",
    );
    extra.push(
      "<span>今日进度 <b>" +
        (t.today_target > 0 ? "+" + t.today_target : t.today_target) +
        "</b></span>",
    );
    return (
      '<div class="card task-card">' +
      ring(t.percent, color) +
      '<div class="task-body">' +
      '<div class="task-title"><strong title="' +
      esc(t.name) +
      '">' +
      esc(t.name) +
      "</strong>" +
      statusTag(t) +
      '<span class="task-pct">' +
      t.percent +
      "<small>%</small></span>" +
      "</div>" +
      '<div class="kv"><span>' +
      esc(t.category || "未分类") +
      "</span>" +
      "<span>当前进度 <b>" +
      t.current +
      "</b> / " +
      t.total +
      "</span></div>" +
      '<div class="bar"><i style="width:' +
      Math.min(t.percent, 100) +
      '%"></i></div>' +
      '<div class="kv"><span>正常进度 <b>' +
      t.normal +
      "</b></span>" +
      extra.join("") +
      "</div>" +
      "</div></div>"
    );
  }

  function lineChart(points) {
    var W = 760,
      H = 220,
      pad = { l: 40, r: 16, t: 18, b: 26 };
    if (!points.length) return '<div class="empty">暂无数据</div>';
    var maxY = 1;
    points.forEach(function (p) {
      maxY = Math.max(maxY, num(p.normal), num(p.actual, 0));
    });
    var n = points.length;
    var base = H - pad.b;
    var ix = function (i) {
      return pad.l + (W - pad.l - pad.r) * (n <= 1 ? 0 : i / (n - 1));
    };
    var iy = function (v) {
      return base - (base - pad.t) * (v / maxY);
    };
    var firstA = -1,
      lastA = -1,
      firstN = -1,
      lastN = -1;
    var trace = function (key) {
      var d = "",
        started = false;
      points.forEach(function (p, i) {
        var v = p[key];
        if (v === null || v === undefined) {
          started = false;
          return;
        }
        if (key === "actual") {
          if (firstA < 0) firstA = i;
          lastA = i;
        } else {
          if (firstN < 0) firstN = i;
          lastN = i;
        }
        d +=
          (started ? " L" : " M") + ix(i).toFixed(1) + " " + iy(v).toFixed(1);
        started = true;
      });
      return d.trim();
    };
    var area = function (d, fi, li) {
      if (!d || fi < 0) return "";
      return (
        d +
        " L" +
        ix(li).toFixed(1) +
        " " +
        base.toFixed(1) +
        " L" +
        ix(fi).toFixed(1) +
        " " +
        base.toFixed(1) +
        " Z"
      );
    };
    var grid = "";
    for (var g = 0; g <= 3; g++) {
      var gy = pad.t + (base - pad.t) * (g / 3);
      var gv = Math.round(maxY * (1 - g / 3));
      grid +=
        '<line x1="' +
        pad.l +
        '" y1="' +
        gy.toFixed(1) +
        '" x2="' +
        (W - pad.r) +
        '" y2="' +
        gy.toFixed(1) +
        '" stroke="var(--divider-soft)" stroke-width="1"/>' +
        '<text x="' +
        (pad.l - 8) +
        '" y="' +
        (gy + 3.5).toFixed(1) +
        '" text-anchor="end" font-size="10" fill="var(--t3)">' +
        gv +
        "</text>";
    }
    var first = points[0].day,
      last = points[n - 1].day;
    var pathNormal = trace("normal"),
      pathActual = trace("actual");
    // 实测数据打点：首点、每周一个、末点
    var dots = "";
    points.forEach(function (p, i) {
      if (p.actual === null || p.actual === undefined) return;
      if (i !== firstA && i !== lastA && i % 7 !== 0) return;
      dots +=
        '<circle cx="' +
        ix(i).toFixed(1) +
        '" cy="' +
        iy(p.actual).toFixed(1) +
        '" r="' +
        (i === lastA ? 4 : 2.4) +
        '" fill="var(--accent)" stroke="var(--bg-elv)" stroke-width="' +
        (i === lastA ? 2 : 1) +
        '"/>';
    });
    return (
      '<svg viewBox="0 0 ' +
      W +
      " " +
      H +
      '" style="width:100%;max-width:820px;height:auto;display:block;margin:0 auto" role="img" aria-label="进度趋势图">' +
      "<defs>" +
      '<linearGradient id="gNormal" x1="0" y1="0" x2="0" y2="1">' +
      '<stop offset="0" stop-color="var(--ontrack)" stop-opacity="0.18"/>' +
      '<stop offset="1" stop-color="var(--ontrack)" stop-opacity="0.01"/></linearGradient>' +
      '<linearGradient id="gActual" x1="0" y1="0" x2="0" y2="1">' +
      '<stop offset="0" stop-color="var(--accent)" stop-opacity="0.30"/>' +
      '<stop offset="1" stop-color="var(--accent)" stop-opacity="0.02"/></linearGradient>' +
      "</defs>" +
      grid +
      (pathNormal
        ? '<path d="' +
          area(pathNormal, firstN, lastN) +
          '" fill="url(#gNormal)"/>'
        : "") +
      (pathActual
        ? '<path d="' +
          area(pathActual, firstA, lastA) +
          '" fill="url(#gActual)"/>'
        : "") +
      '<text x="' +
      pad.l +
      '" y="' +
      (H - 8) +
      '" font-size="10" fill="var(--t3)">' +
      first +
      "</text>" +
      '<text x="' +
      (W - pad.r) +
      '" y="' +
      (H - 8) +
      '" text-anchor="end" font-size="10" fill="var(--t3)">' +
      last +
      "</text>" +
      (pathNormal
        ? '<path d="' +
          pathNormal +
          '" fill="none" stroke="var(--ontrack)" stroke-width="2" stroke-dasharray="5 4"/>'
        : "") +
      (pathActual
        ? '<path d="' +
          pathActual +
          '" fill="none" stroke="var(--accent)" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round"/>'
        : "") +
      dots +
      "</svg>" +
      '<div class="kv" style="margin-top:8px"><span><b style="color:var(--accent)">━</b> 实际进度</span>' +
      '<span><b style="color:var(--ontrack)">┄</b> 正常进度</span></div>'
    );
  }

  /* ----------------------------------------------------------- 视图：总览 */
  function viewDashboard() {
    var data = state.data,
      o = data.overview,
      s = o.summary;
    var stats = [
      ["任务总数", s.task_count + " <small>个</small>"],
      ["总体完成", s.percent + "<small>%</small>"],
      ["已完成", s.current + " <small>/ " + s.total + "</small>"],
      ["今日进度", "+" + s.today_target + " <small>任务点</small>"],
      ["领先 / 落后", s.ahead + " <small>/</small> " + s.behind],
    ]
      .map(function (row) {
        return (
          '<div class="card stat"><span class="k">' +
          row[0] +
          '</span><span class="v">' +
          row[1] +
          "</span></div>"
        );
      })
      .join("");

    var cards = o.tasks.length
      ? o.tasks.map(taskCard).join("")
      : '<div class="card empty">还没有任务，去「配置中心」添加吧</div>';

    var rot = data.rotation;
    var slotTotal = rot.total_slots || 0;
    var slotDone = rot.done_slots || 0;
    var rotPct = slotTotal ? Math.round((slotDone / slotTotal) * 100) : 0;

    // 每节课的记录进度（番茄Todo 那种「进度 + 清单」）
    var lessonRows = rot.lessons
      .map(function (l) {
        var recorded = l.slots.filter(function (x) {
          return (x.note || "").trim() !== "";
        }).length;
        var pct = l.slots.length ? (recorded / l.slots.length) * 100 : 0;
        return (
          '<div class="row"><span class="name">' +
          esc(l.title) +
          '</span><span class="bar"><i style="width:' +
          pct +
          '%"></i></span><span class="num">' +
          recorded +
          "/" +
          l.slots.length +
          "</span></div>"
        );
      })
      .join("");

    // 今日科目分布（多科目才有意义）
    var counts = {};
    rot.lessons.forEach(function (l) {
      l.slots.forEach(function (x) {
        if (!x.subject) return;
        counts[x.subject] = (counts[x.subject] || 0) + 1;
      });
    });
    var subjKeys = Object.keys(counts);
    var subjRows =
      subjKeys.length > 1
        ? subjKeys
            .map(function (k) {
              return (
                '<div class="row"><span class="name" title="' +
                esc(k) +
                '">' +
                esc(k) +
                '</span><span class="bar"><i style="width:' +
                (counts[k] / slotTotal) * 100 +
                '%"></i></span><span class="num">' +
                counts[k] +
                " 段</span></div>"
              );
            })
            .join("")
        : "";

    var color =
      rotPct >= 100
        ? "var(--green)"
        : rotPct > 0
          ? "var(--brand-2)"
          : "var(--bg-mute)";
    var rotHtml =
      '<div class="today-sum">' +
      ring(rotPct, color) +
      '<div class="today-kv">' +
      "<b>" +
      slotDone +
      " / " +
      slotTotal +
      "</b>" +
      "<span>个时段已记录</span></div></div>" +
      (lessonRows
        ? '<div class="rows" style="margin-top:14px">' + lessonRows + "</div>"
        : "") +
      (subjRows
        ? '<div class="rows" style="margin-top:14px">' + subjRows + "</div>"
        : "");

    return (
      '<section class="grid stats">' +
      stats +
      "</section>" +
      '<section><div class="card-head"><h3>任务进度</h3><span class="muted">基准日期 ' +
      esc(data.overview.ref_date) +
      "</span></div>" +
      '<div class="grid cols">' +
      cards +
      "</div></section>" +
      '<section class="grid">' +
      '<div class="card"><div class="card-head"><h3>今日轮转</h3><span class="muted">' +
      (rot.is_weekend
        ? "周末 · " + rot.courses + " 节"
        : "工作日 · " + rot.courses + " 节") +
      " · 已完成 " +
      rot.done_slots +
      "/" +
      rot.total_slots +
      " 个时段</span></div>" +
      '<div class="rows">' +
      rotHtml +
      "</div></div></section>"
    );
  }

  /* ----------------------------------------------------------- 视图：进度 */
  function viewProgress() {
    var o = state.data.overview;
    if (!o.tasks.length) return '<div class="card empty">还没有任务</div>';
    var rows = o.tasks
      .map(function (t) {
        var name = esc(t.name);
        return (
          "<tr>" +
          '<td data-label="任务"><strong>' +
          esc(t.name) +
          "</strong>" +
          '<br><span class="muted">' +
          esc(t.category || "未分类") +
          (t.note ? " · " + esc(t.note) : "") +
          "</span></td>" +
          '<td data-label="当前进度">' +
          t.current +
          " / " +
          t.total +
          "</td>" +
          '<td data-label="正常进度">' +
          (t.timed ? t.normal : "0") +
          "</td>" +
          '<td class="' +
          (t.timed && t.diff > 0 ? "pos" : t.timed && t.diff < 0 ? "neg" : "") +
          '" data-label="相差进度">' +
          (t.timed ? (t.diff > 0 ? "+" : "") + t.diff : "0") +
          "</td>" +
          '<td data-label="今日进度">' +
          (t.timed ? "+" + t.today_target : "0") +
          "</td>" +
          '<td data-label="状态">' +
          statusTag(t) +
          "</td>" +
          '<td data-label="快捷记一笔"><div class="quick">' +
          '<button class="btn mini" data-action="bump" data-task="' +
          name +
          '" data-delta="-5">−5</button>' +
          '<button class="btn mini" data-action="bump" data-task="' +
          name +
          '" data-delta="-1">−1</button>' +
          '<input type="number" class="cur-input" min="0" max="' +
          t.total +
          '" value="' +
          t.current +
          '" data-task="' +
          name +
          '">' +
          '<button class="btn mini" data-action="bump" data-task="' +
          name +
          '" data-delta="1">+1</button>' +
          '<button class="btn mini" data-action="bump" data-task="' +
          name +
          '" data-delta="5">+5</button>' +
          "</div></td>" +
          "</tr>"
        );
      })
      .join("");

    var tasks = o.tasks;
    if (
      !state.seriesTask ||
      !tasks.some(function (t) {
        return t.name === state.seriesTask;
      })
    ) {
      state.seriesTask = tasks[0].name;
    }
    var options = tasks
      .map(function (t) {
        return (
          '<option value="' +
          esc(t.name) +
          '"' +
          (t.name === state.seriesTask ? " selected" : "") +
          ">" +
          esc(t.name) +
          "</option>"
        );
      })
      .join("");
    var chart = state.series
      ? lineChart(state.series)
      : '<div class="empty">加载中…</div>';

    return (
      '<div class="card"><div class="card-head"><h3>进度明细</h3>' +
      '<span class="muted">改完离开输入框自动保存，或用快捷按钮记一笔</span>' +
      '<button class="btn" data-action="export-progress"><svg><use href="#i-download"/></svg>导出TXT</button></div>' +
      '<div class="table-scroll stack"><table class="progress-table"><thead><tr>' +
      "<th>任务名称</th><th>当前进度</th><th>正常进度</th>" +
      "<th>相差进度</th>" +
      "<th>今日进度</th><th>状态</th><th>快捷记一笔</th>" +
      "</tr></thead><tbody>" +
      rows +
      "</tbody></table></div></div>" +
      '<div class="card"><div class="card-head"><h3>趋势对比</h3>' +
      '<select id="seriesTask" style="width:auto;min-width:200px">' +
      options +
      "</select></div>" +
      '<div id="chartBox">' +
      chart +
      "</div></div>"
    );
  }

  /* ----------------------------------------------------- 时段记录保存 */
  function saveSlotLog(input) {
    var body = {
      date: input.dataset.date,
      lesson: Number(input.dataset.lesson),
      slot: Number(input.dataset.slot),
      note: input.value,
    };
    api("/api/rotation/log", { method: "POST", body: body })
      .then(function (res) {
        // 后端规则：有内容即视为完成，清空即取消完成
        var row = input.closest(".slot");
        if (row) row.classList.toggle("done", !!res.record.done);
        // 即时更新顶部计数与进度条
        var notes = $$("#view .slot-note");
        var done = 0;
        notes.forEach(function (n) {
          if (n.value.trim()) done++;
        });
        var rotDone = $("#rotDone");
        var bar = $("#rotBar i");
        if (rotDone) rotDone.textContent = done + "/" + notes.length;
        if (bar && notes.length) {
          bar.style.width = Math.min((done / notes.length) * 100, 100) + "%";
        }
        toast(res.record.done ? "已记录该时段" : "已清空该时段记录");
      })
      .catch(function (err) {
        toast(err.message, true);
      });
  }

  function saveCurInput(input) {
    var task = input.dataset.task;
    var value = Math.max(0, num(input.value));
    input.value = value;
    var payload = {};
    payload[task] = value;
    api("/api/progress", {
      method: "POST",
      body: { items: payload, date: state.refDate },
    })
      .then(function (res) {
        state.data = res.state;
        toast(task + " → " + value);
        paint();
      })
      .catch(function (err) {
        toast(err.message, true);
      });
  }

  /* ----------------------------------------------------------- 视图：轮转 */
  function viewRotation() {
    var rot = state.data.rotation;
    var percent = rot.total_slots
      ? (rot.done_slots / rot.total_slots) * 100
      : 0;
    var lessons = rot.lessons.length
      ? rot.lessons
          .map(function (l) {
            var slots = l.slots
              .map(function (s) {
                return (
                  '<div class="slot' +
                  (s.done ? " done" : "") +
                  '">' +
                  '<span class="slot-no">' +
                  s.index +
                  "</span>" +
                  '<span class="slot-sub" title="' +
                  esc(s.subject) +
                  '">' +
                  esc(s.subject || "—") +
                  "</span>" +
                  '<input class="slot-note" type="text" data-date="' +
                  esc(rot.date) +
                  '" data-lesson="' +
                  (l.index - 1) +
                  '" data-slot="' +
                  (s.index - 1) +
                  '" value="' +
                  esc(s.note) +
                  '" placeholder="写下这个时段完成了什么…">' +
                  "</div>"
                );
              })
              .join("");
            var extras = l.extras.length
              ? '<div class="lesson-extra">附加任务：' +
                l.extras.map(esc).join("、") +
                "</div>"
              : "";
            return (
              '<div class="lesson"><h4>' +
              esc(l.title) +
              "</h4>" +
              slots +
              extras +
              "</div>"
            );
          })
          .join("")
      : '<div class="empty">未配置科目，请先到「配置中心」填写</div>';

    return (
      '<div class="card"><div class="card-head"><h3>今日记录</h3>' +
      '<span class="muted">有记录就算完成，离开输入框自动保存</span>' +
      '<button class="btn" data-action="download-rotation"><svg><use href="#i-download"/></svg>导出TXT</button>' +
      "</div>" +
      '<div class="kv" style="margin-bottom:8px">' +
      '<span>已记录 <b id="rotDone">' +
      rot.done_slots +
      "/" +
      rot.total_slots +
      "</b> 个时段</span></div>" +
      '<div class="bar" id="rotBar"><i style="width:' +
      percent +
      '%"></i></div>' +
      '<div class="rows" style="margin-top:14px">' +
      lessons +
      "</div>" +
      '<textarea id="rotationText" hidden>' +
      esc(state.data.rotation_text || "") +
      "</textarea></div>"
    );
  }

  /* ----------------------------------------------------------- 视图：周视图 */
  /* 一节课里各时段的科目压成一行短标签 */
  function shortSubjects(slots) {
    var names = slots.map(function (s) {
      return s.subject || "—";
    });
    var uniq = names.filter(function (v, i) {
      return names.indexOf(v) === i;
    });
    if (uniq.length === 1) return uniq[0] + " ×" + names.length;
    return names.join(" → ");
  }

  /* 已记录几个时段（写下内容才算），周视图用它一眼看出进度 */
  function recordedCount(slots) {
    return slots.filter(function (s) {
      return (s.note || "").trim() !== "";
    }).length;
  }

  function viewWeek() {
    var w = state.week;
    if (!w)
      return '<div class="card"><div class="empty">正在载入本周…</div></div>';
    var tot = w.totals;
    var pct = tot.slots ? (tot.done / tot.slots) * 100 : 0;
    var rows0 = w.days[0] ? w.days[0].lessons : [];

    /* 桌面端：Excel 式网格，行 = 节课，列 = 日期 */
    var grid =
      '<div class="week-grid"><div class="week-head"><span class="wk-corner">时间段</span>' +
      w.days
        .map(function (d) {
          return (
            '<span class="wk-day' +
            (d.is_today ? " today" : "") +
            (d.is_weekend ? " we" : "") +
            '"><b>' +
            esc(d.weekday) +
            "</b><i>" +
            esc(d.md) +
            "</i><em>" +
            d.slots_done +
            "/" +
            d.slots_total +
            "</em></span>"
          );
        })
        .join("") +
      "</div>" +
      rows0
        .map(function (_, li) {
          return (
            '<div class="week-row"><span class="wk-label">' +
            esc(rows0[li].title) +
            "</span>" +
            w.days
              .map(function (d) {
                var lesson = d.lessons[li];
                if (!lesson) return '<div class="wk-cell"></div>';
                var recorded = recordedCount(lesson.slots);
                var total = lesson.slots.length;
                return (
                  '<button class="wk-cell' +
                  (recorded && recorded === total ? " full" : "") +
                  '" data-action="week-open" data-date="' +
                  esc(d.date) +
                  '"><span class="wk-sub" title="' +
                  esc(shortSubjects(lesson.slots)) +
                  '">' +
                  esc(shortSubjects(lesson.slots)) +
                  '</span><span class="wk-num">' +
                  (recorded ? recorded + "/" + total + " 已记" : "未记录") +
                  "</span></button>"
                );
              })
              .join("") +
            "</div>"
          );
        })
        .join("") +
      "</div>";

    /* 移动端：按天竖排，避免横向滚动 */
    var list = w.days
      .map(function (d) {
        return (
          '<div class="wk-card' +
          (d.is_today ? " today" : "") +
          '"><div class="wk-card-head"><b>' +
          esc(d.weekday) +
          "</b><i>" +
          esc(d.md) +
          "</i><em>" +
          d.slots_done +
          "/" +
          d.slots_total +
          '</em><button class="btn mini" data-action="week-open" data-date="' +
          esc(d.date) +
          '">打开</button></div>' +
          d.lessons
            .map(function (lesson) {
              return (
                '<div class="wk-card-row"><span class="wk-label">' +
                esc(lesson.title) +
                '</span><span class="wk-sub" title="' +
                esc(shortSubjects(lesson.slots)) +
                '">' +
                esc(shortSubjects(lesson.slots)) +
                '</span><span class="wk-num">' +
                recordedCount(lesson.slots) +
                "/" +
                lesson.slots.length +
                "</span></div>"
              );
            })
            .join("") +
          "</div>"
        );
      })
      .join("");

    var subjectChart =
      w.subjects.length > 1
        ? '<div class="chart-block"><h4>本周科目分布</h4>' +
          w.subjects
            .map(function (it) {
              var p = it.count ? (it.done / it.count) * 100 : 0;
              return (
                '<div class="row"><span class="name" title="' +
                esc(it.name) +
                '">' +
                esc(it.name) +
                '</span><span class="bar"><i style="width:' +
                p +
                '%"></i></span><span class="num">' +
                it.done +
                "/" +
                it.count +
                "</span></div>"
              );
            })
            .join("") +
          "</div>"
        : "";

    return (
      '<div class="card"><div class="card-head"><h3>周视图</h3>' +
      '<span class="muted">' +
      esc(w.start) +
      " ~ " +
      esc(w.end) +
      "</span>" +
      '<div class="week-nav">' +
      '<button class="btn mini" data-action="week-prev">‹ 上周</button>' +
      '<button class="btn mini" data-action="week-now">本周</button>' +
      '<button class="btn mini" data-action="week-next">下周 ›</button>' +
      "</div></div>" +
      '<div class="kv" style="margin-bottom:8px"><span>本周已记录 <b>' +
      tot.done +
      "/" +
      tot.slots +
      "</b> 个时段</span><span>点任意格子进入当天记录</span></div>" +
      '<div class="bar" style="margin-bottom:14px"><i style="width:' +
      pct +
      '%"></i></div>' +
      grid +
      list +
      "</div>" +
      '<div class="card"><div class="card-head"><h3>完成情况</h3>' +
      '<span class="muted">本周 / 近 14 天 / 近 12 周</span></div>' +
      '<div class="grid three">' +
      '<div class="chart-block"><h4>本周每天完成</h4>' +
      chartWeekRate(w.days) +
      "</div>" +
      '<div class="chart-block"><h4>近 14 天完成时段</h4>' +
      chartTrend(w.trend) +
      "</div>" +
      '<div class="chart-block"><h4>近 12 周热力</h4>' +
      chartHeat(w.heatmap) +
      "</div>" +
      "</div>" +
      subjectChart +
      "</div>"
    );
  }

  /* 柱状图：每天完成多少个时段 */
  /* 近 14 天完成时段：横向条列表，与「本周每天完成」风格统一 */
  function chartTrend(items) {
    var max = Math.max.apply(
      null,
      items
        .map(function (i) {
          return i.done;
        })
        .concat([1]),
    );
    return (
      '<div class="chart-rows dense">' +
      items
        .map(function (it) {
          var pct = max ? (it.done / max) * 100 : 0;
          return (
            '<div class="row"><span class="name">' +
            esc(it.md) +
            '</span><span class="bar"><i style="width:' +
            pct +
            '%"></i></span><span class="num">' +
            it.done +
            "</span></div>"
          );
        })
        .join("") +
      "</div>"
    );
  }

  /* 热力格：12 周 × 7 天。用 CSS 网格而不是 SVG，宽度自适应列宽，不会留白 */
  function chartHeat(items) {
    var max = Math.max.apply(
      null,
      items
        .map(function (i) {
          return i.done;
        })
        .concat([1]),
    );
    var cells = items
      .map(function (it) {
        var ratio = it.done / max;
        var level = !it.done ? 0 : ratio > 0.66 ? 3 : ratio > 0.33 ? 2 : 1;
        return (
          '<i class="hc h' +
          level +
          '" title="' +
          esc(it.day) +
          "：" +
          it.done +
          "/" +
          it.total +
          '"></i>'
        );
      })
      .join("");
    return '<div class="heat-grid">' + cells + "</div>";
  }

  /* 本周每天完成率：横向条，同样自适应宽度 */
  function chartWeekRate(days) {
    return (
      '<div class="chart-rows">' +
      days
        .map(function (d) {
          var pct = d.slots_total ? (d.slots_done / d.slots_total) * 100 : 0;
          return (
            '<div class="row"><span class="name' +
            (d.is_today ? " today" : "") +
            '">' +
            esc(d.weekday) +
            '</span><span class="bar"><i style="width:' +
            pct +
            '%"></i></span><span class="num">' +
            d.slots_done +
            "/" +
            d.slots_total +
            "</span></div>"
          );
        })
        .join("") +
      "</div>"
    );
  }

  /* ----------------------------------------------------------- 视图：文本 */
  /* ----------------------------------------------------------- 视图：配置 */
  function viewConfig() {
    var p = state.draft;
    var taskRows = p.tasks
      .map(function (t, i) {
        return (
          "<tr>" +
          '<td data-label="任务名称"><input type="text" data-task-row="' +
          i +
          '" data-key="name" value="' +
          esc(t.name) +
          '"></td>' +
          '<td data-label="任务总量"><input type="number" min="0" data-task-row="' +
          i +
          '" data-key="total" value="' +
          t.total +
          '"></td>' +
          '<td data-label="所属大类"><input type="text" data-task-row="' +
          i +
          '" data-key="category" value="' +
          esc(t.category || "") +
          '" placeholder="不填默认未分类"></td>' +
          '<td data-label="当前进度"><input type="number" min="0" data-task-row="' +
          i +
          '" data-key="current" value="' +
          t.current +
          '"></td>' +
          '<td data-label="备注说明"><input type="text" data-task-row="' +
          i +
          '" data-key="note" value="' +
          esc(t.note) +
          '" placeholder="例如：课程+实操+笔记"></td>' +
          '<td data-label="开始日期"><input type="date" data-task-row="' +
          i +
          '" data-key="start" value="' +
          esc(t.start || "") +
          '"></td>' +
          '<td data-label="结束日期"><input type="date" data-task-row="' +
          i +
          '" data-key="end" value="' +
          esc(t.end || "") +
          '"></td>' +
          '<td><button class="btn ghost" data-action="del-task" data-index="' +
          i +
          '">删除</button></td></tr>'
        );
      })
      .join("");

    var subjects =
      p.rotation.subjects
        .map(function (s, i) {
          return (
            '<span class="chip" draggable="true">' +
            '<span class="grip">≡</span>' +
            '<span class="chip-name">' +
            esc(s) +
            "</span>" +
            '<button data-action="del-subject" data-index="' +
            i +
            '">×</button></span>'
          );
        })
        .join("") ||
      '<span class="muted" style="font-size:12.5px">暂无科目</span>';
    var fixed =
      p.rotation.fixed_tasks
        .map(function (s, i) {
          return (
            '<span class="chip" draggable="true">' +
            '<span class="grip">≡</span>' +
            '<span class="chip-name">' +
            esc(s) +
            "</span>" +
            '<button data-action="del-fixed" data-index="' +
            i +
            '">×</button></span>'
          );
        })
        .join("") ||
      '<span class="muted" style="font-size:12.5px">暂无固定任务</span>';

    return (
      '<div class="card"><div class="card-head"><h3>学习任务</h3>' +
      '<span class="muted">所属大类直接输入，留空默认「未分类」</span>' +
      '<button class="btn" data-action="add-task">新增任务</button></div>' +
      '<div class="table-scroll stack"><table class="wide"><thead><tr><th>任务名称</th><th>任务总量</th><th>所属大类</th><th>当前进度</th><th>备注说明</th><th>开始日期</th><th>结束日期</th><th></th></tr></thead>' +
      "<tbody>" +
      (taskRows || '<tr><td colspan="8" class="empty">暂无任务</td></tr>') +
      "</tbody></table></div></div>" +
      '<div class="card"><div class="card-head"><h3>科目与固定任务</h3>' +
      '<span class="muted">排课时按顺序轮换；固定任务接在每节课末尾</span></div>' +
      '<div class="form">' +
      '<div class="field"><label>科目列表</label><div class="chips" id="subjectsBox">' +
      subjects +
      "</div>" +
      '<div class="inline" style="margin-top:8px"><input type="text" id="newSubject" placeholder="科目名" style="width:200px;flex:none">' +
      '<button class="btn" data-action="add-subject">添加</button></div></div>' +
      '<div class="field"><label>固定任务</label><div class="chips" id="fixedBox">' +
      fixed +
      "</div>" +
      '<div class="inline" style="margin-top:8px"><input type="text" id="newFixed" placeholder="固定任务" style="width:200px;flex:none">' +
      '<button class="btn" data-action="add-fixed">添加</button></div></div>' +
      "</div></div>" +
      '<div class="card"><div class="card-head"><h3>推算与排课</h3>' +
      '<span class="muted">一般不用改</span></div><div class="form">' +
      '<div class="fields five">' +
      '<div class="field"><label>工作日课程数</label><input type="number" min="0" id="cfgRotDaily" value="' +
      p.rotation.daily_courses +
      '"></div>' +
      '<div class="field"><label>周末课程数</label><input type="number" min="0" id="cfgRotWeekend" value="' +
      p.rotation.weekend_courses +
      '"></div>' +
      '<div class="field"><label>每节课时间段数</label><input type="number" min="0" id="cfgSubPer" value="' +
      p.rotation.sub_per_course +
      '"></div>' +
      '<div class="field"><label>取整规则</label><select id="cfgRound">' +
      '<option value="floor"' +
      (p.round_mode === "floor" ? " selected" : "") +
      ">向下取整</option>" +
      '<option value="round"' +
      (p.round_mode === "round" ? " selected" : "") +
      ">四舍五入</option></select></div>" +
      '<div class="field"><label>轮转基准日</label><input type="date" id="cfgRotBase" value="' +
      esc(p.rotation.base_date || "") +
      '"></div>' +
      "</div></div></div>"
    );
  }

  /* ----------------------------------------------------------- 视图：数据 */
  /* 仅管理员可见：账号管理 */
  function adminCard() {
    if (!state.auth || !state.auth.user || state.auth.user.role !== "admin") {
      return "";
    }
    return (
      '<div class="card"><div class="card-head"><h3>账号管理</h3>' +
      '<span class="muted">全部账号都在这里</span>' +
      '<button class="btn" data-action="new-user">新建账号</button></div>' +
      '<div class="list" id="userList"><div class="empty">加载中…</div></div></div>'
    );
  }

  function loadUsers() {
    if (!state.auth || !state.auth.user || state.auth.user.role !== "admin") {
      return;
    }
    api("/api/admin/users")
      .then(function (res) {
        var box = $("#userList");
        if (!box) return;
        var me = state.auth.user;
        box.innerHTML = res.items
          .map(function (u) {
            var isMe = u.id === me.id;
            return (
              '<div class="list-item"><div class="grow"><strong>' +
              esc(u.username) +
              (isMe ? "（我）" : "") +
              "</strong>" +
              '<div class="sub">' +
              (u.role === "admin" ? "管理员" : "普通用户") +
              (u.disabled ? " · 已停用" : "") +
              " · 最近登录 " +
              esc(u.last_login || "从未") +
              "</div></div>" +
              '<div class="acts">' +
              (u.role === "admin"
                ? ""
                : '<button class="btn mini" data-action="user-role" data-id="' +
                  u.id +
                  '" data-role="admin">设为管理员</button>') +
              (isMe
                ? ""
                : '<button class="btn mini" data-action="user-toggle" data-id="' +
                  u.id +
                  '" data-disabled="' +
                  (u.disabled ? "0" : "1") +
                  '">' +
                  (u.disabled ? "启用" : "停用") +
                  "</button>") +
              '<button class="btn mini" data-action="user-reset" data-id="' +
              u.id +
              '">重置密码</button>' +
              '<button class="btn mini" data-action="user-email" data-id="' +
              u.id +
              '" data-email="' +
              esc(u.email || "") +
              '">邮箱</button>' +
              (isMe
                ? ""
                : '<button class="btn mini" data-action="user-delete" data-id="' +
                  u.id +
                  '">删除</button>') +
              "</div></div>"
            );
          })
          .join("");
      })
      .catch(function (err) {
        toast(err.message, true);
      });
  }

  function viewData() {
    return (
      '<div class="card"><div class="card-head"><h3>云端同步</h3>' +
      '<span class="muted" id="syncHint">检测中…</span></div>' +
      '<div class="form"><div class="fields">' +
      '<div class="field"><label>云端地址</label><input type="text" id="syncBase" value="" ' +
      'placeholder="如 http://192.168.1.100:8001"></div>' +
      '<div class="field"><label>云端用户名</label><input type="text" id="cfgSyncUser" value="" ' +
      'placeholder="填云端注册的账号"></div>' +
      '<div class="field"><label>云端密码</label><input type="password" id="syncPwd" value="" ' +
      'placeholder="未设密码可留空"></div>' +
      "</div>" +
      '<div class="inline end">' +
      '<button class="btn" data-action="sync-pull">从云端拉取（覆盖本地）</button>' +
      '<button class="btn primary" data-action="sync-push">推送到云端（覆盖云端）</button>' +
      "</div></div></div>" +
      '<div class="card"><div class="card-head"><h3>我的账号</h3>' +
      '<span class="muted">' +
      esc(
        (state.auth && state.auth.user
          ? state.auth.user.username +
            (state.auth.user.role === "admin" ? " · 管理员" : "")
          : "") + " · 数据仅你本人可见",
      ) +
      "</span></div>" +
      '<div class="form">' +
      '<p class="hint ok hidden" id="pwMsg"></p>' +
      '<div class="row-line">' +
      '<div class="row-fields">' +
      '<div class="field"><label>原密码</label><input type="password" id="pwOld" autocomplete="current-password"></div>' +
      '<div class="field"><label>新密码（至少 6 位）</label><input type="password" id="pwNew" autocomplete="new-password"></div>' +
      "</div>" +
      '<div class="row-act">' +
      '<button class="btn primary" data-action="change-password">修改密码</button>' +
      "</div></div>" +
      emailBindCard() +
      '<div class="inline" style="margin-top:16px;flex-wrap:wrap">' +
      '<button class="btn" data-action="logout">退出登录</button>' +
      '<button class="btn" data-action="clear-slotlogs">清空时段记录</button>' +
      '<button class="btn" data-action="clear-history">清空进度记录</button>' +
      '<button class="btn" data-action="clear-logs">清空操作日志</button>' +
      "</div>" +
      '<p class="hint" style="margin-top:10px">清空只清除你自己的记录与日志，不动任务与配置。</p>' +
      "</div></div>" +
      adminCard() +
      '<div class="card"><div class="card-head"><h3>操作日志</h3>' +
      '<button class="btn" data-action="load-logs">刷新</button></div>' +
      '<div class="list" id="logList"><div class="empty">加载中…</div></div></div>' +
      '<p class="hint">' +
      esc(state.data.meta ? "KJ云学习 v" + state.data.meta.version : "") +
      "</p>"
    );
  }

  /* 我的账号 → 邮箱绑定（用于找回密码） */
  function emailBindCard() {
    var smtp = (state.auth && state.auth.mail && state.auth.mail.smtp) || mailStatus.smtp;
    if (!smtp) return "";
    var current =
      (state.auth && state.auth.user && state.auth.user.email) || "";
    if (current) {
      return (
        '<p class="hint ok hidden" id="emailBindMsg"></p>' +
        '<div class="row-line" style="margin-top:14px">' +
        '<div class="row-fields">' +
        '<div class="field"><label>换绑邮箱（当前 ' + esc(current) + '）</label>' +
        '<input type="email" id="bindEmail" placeholder="新邮箱地址"></div>' +
        '<div class="field"><label>验证码</label>' +
        '<div class="code-row">' +
        '<input type="text" id="bindCode" placeholder="6 位数字" inputmode="numeric" maxlength="10">' +
        '<button class="btn" type="button" data-action="bind-send-code">获取验证码</button>' +
        "</div></div>" +
        "</div>" +
        '<div class="row-act">' +
        '<button class="btn primary" data-action="bind-email-submit">确认换绑</button>' +
        "</div></div>"
      );
    }
    return (
      '<p class="hint ok hidden" id="emailBindMsg"></p>' +
      '<div class="row-line" style="margin-top:14px">' +
      '<div class="row-fields">' +
      '<div class="field"><label>绑定邮箱（用于找回密码）</label>' +
      '<input type="email" id="bindEmail" placeholder="你的邮箱地址"></div>' +
      '<div class="field"><label>验证码</label>' +
      '<div class="code-row">' +
      '<input type="text" id="bindCode" placeholder="6 位数字" inputmode="numeric" maxlength="10">' +
      '<button class="btn" type="button" data-action="bind-send-code">获取验证码</button>' +
      "</div></div>" +
      "</div>" +
      '<div class="row-act">' +
      '<button class="btn primary" data-action="bind-email-submit">绑定邮箱</button>' +
      "</div></div>"
    );
  }

  /* ----------------------------------------------------------- 渲染调度 */
  var VIEW_META = {
    dashboard: ["学习总览", "进度、节奏与今日安排"],
    progress: ["进度更新", "逐项核对并更新完成量"],
    week: ["一周视图", "整周安排一览"],
    rotation: ["今日记录", "按时段勾选完成并记录做了什么"],
    text: ["文本导入导出", "可选的批量粘贴 / 留档"],
    config: ["配置中心", "计划、任务与轮转参数"],
    data: ["数据管理", "同步、清空与账号"],
  };

  function paint() {
    var meta = VIEW_META[state.view];
    $("#pageTitle").textContent = meta[0];
    $("#pageSub").textContent = meta[1];
    $$("[data-view]").forEach(function (a) {
      a.classList.toggle("active", a.dataset.view === state.view);
    });
    $("#datePicker").value = state.refDate;
    var me = (state.auth && state.auth.user) || null;
    $("#connPill").className = "pill ok";
    $("#connPill").lastElementChild.textContent = me
      ? me.username + (me.role === "admin" ? " · 管理员" : "")
      : "运行正常";
    $("#verText").textContent =
      "v" + state.data.meta.version + " · " + state.data.meta.today;
    var pill = $("#connPill");
    pill.className = "pill ok";
    pill.lastElementChild.textContent = "运行正常";

    var render = {
      dashboard: viewDashboard,
      progress: viewProgress,
      week: viewWeek,
      rotation: viewRotation,
      config: viewConfig,
      data: viewData,
    }[state.view];
    $("#view").innerHTML = render();

    if (state.view === "progress") {
      loadSeries();
    }
    if (state.view === "week") {
      loadWeek({ silent: true });
    }
    if (state.view === "data") {
      loadLogs();
      loadSync();
      loadUsers();
    }
  }

  function setView(view) {
    state.view = view;
    if (window.location.hash !== "#" + view) {
      window.location.hash = view;
    }
    paint();
  }

  function addDays(iso, days) {
    var p = String(iso).split("-");
    var d = new Date(Number(p[0]), Number(p[1]) - 1, Number(p[2]) + days);
    var m = d.getMonth() + 1;
    var day = d.getDate();
    return (
      d.getFullYear() +
      "-" +
      (m < 10 ? "0" + m : m) +
      "-" +
      (day < 10 ? "0" + day : day)
    );
  }

  /* 周数据只在周视图用，单独取；渲染只替换视图容器，不整页重绘 */
  function loadWeek(opts) {
    opts = opts || {};
    var query = state.weekStart ? "?start=" + state.weekStart : "";
    return api("/api/week" + query)
      .then(function (res) {
        state.week = res;
        state.weekStart = res.start;
        if (state.view === "week") {
          $("#view").innerHTML = viewWeek();
        }
        return res;
      })
      .catch(function (err) {
        if (!opts.silent) toast(err.message, true);
      });
  }

  /* ----------------------------------------------------------- 数据加载 */
  function loadSeries() {
    var name = state.seriesTask;
    if (!name) return;
    api(
      "/api/series?task=" +
        encodeURIComponent(name) +
        "&days=60&date=" +
        state.refDate,
    )
      .then(function (res) {
        if (state.view !== "progress" || state.seriesTask !== name) return;
        state.series = res.points;
        var box = $("#chartBox");
        if (box) box.innerHTML = lineChart(res.points);
      })
      .catch(function (err) {
        toast(err.message, true);
      });
  }

  function loadSync() {
    api("/api/sync")
      .then(function (res) {
        var base = $("#syncBase");
        if (!base) return;
        if (res.base_url) base.value = res.base_url;
        var userBox = $("#cfgSyncUser");
        if (userBox && res.username) userBox.value = res.username;
        $("#syncPwd").placeholder = res.has_password
          ? "已保存，留空表示不修改"
          : "未设密码可留空";
        var hint = $("#syncHint");
        if (!res.base_url) {
          hint.textContent = "尚未配置";
        } else if (res.cloud_ok) {
          hint.textContent =
            "本地 " +
            (res.local_updated_at || "—") +
            " ｜ 云端 " +
            (res.cloud_updated_at || "—");
        } else {
          hint.textContent = "云端不可达：" + (res.cloud_error || "未知错误");
        }
      })
      .catch(function (err) {
        toast(err.message, true);
      });
  }

  function runSync(direction) {
    var base = $("#syncBase").value.trim();
    var password = $("#syncPwd").value;
    if (!base) {
      toast("请先填写云端地址", true);
      return;
    }
    var label = direction === "push" ? "推送到云端" : "从云端拉取";
    if (!window.confirm(label + "会整份覆盖对方数据，确定继续？")) {
      return;
    }
    api("/api/sync", {
      method: "POST",
      body: {
        direction: direction,
        base_url: base,
        username: ($("#cfgSyncUser") || { value: "" }).value.trim(),
        password: password,
      },
    })
      .then(function (res) {
        state.data = res.state;
        state.draft = clone(res.state.plan);
        $("#syncPwd").value = "";
        toast(label + "完成");
        loadSync();
      })
      .catch(function (err) {
        toast(err.message, true);
      });
  }

  function loadLogs() {
    api("/api/logs?limit=200")
      .then(function (res) {
        var box = $("#logList");
        if (!box) return;
        if (!res.items.length) {
          box.innerHTML = '<div class="empty">暂无日志</div>';
          return;
        }
        box.innerHTML = res.items
          .map(function (item) {
            return (
              '<div class="list-item"><div class="grow"><strong>' +
              esc(item.message) +
              "</strong>" +
              '<div class="sub">' +
              esc(item.created_at) +
              (item.level === "warn" ? " · 警告" : "") +
              "</div></div></div>"
            );
          })
          .join("");
      })
      .catch(function (err) {
        toast(err.message, true);
      });
  }

  /* 浏览器 textarea 会把 CRLF 归一成 LF，导出前按配置还原，保证与目标格式一致。 */
  function configuredEol() {
    return "\r\n"; // 导出固定 Windows 换行
  }

  function withEol(text) {
    return String(text)
      .replace(/\r\n|\r|\n/g, "\n")
      .replace(/\n/g, configuredEol());
  }

  function download(filename, text) {
    var blob = new Blob([text], { type: "text/plain;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () {
      URL.revokeObjectURL(url);
    }, 1000);
  }

  /* ----------------------------------------------------------- 配置读写 */
  function syncConfigFromDom() {
    var p = state.draft;
    p.round_mode = $("#cfgRound").value;
    p.rotation.sub_per_course = num($("#cfgSubPer").value);
    p.rotation.daily_courses = num($("#cfgRotDaily").value);
    p.rotation.weekend_courses = num($("#cfgRotWeekend").value);
    var baseBox = $("#cfgRotBase");
    p.rotation.base_date = baseBox ? baseBox.value : "";

    $$("#view [data-task-row]").forEach(function (input) {
      var i = num(input.dataset.taskRow),
        key = input.dataset.key,
        t = p.tasks[i];
      if (!t) return;
      if (key === "total" || key === "current") t[key] = num(input.value);
      else t[key] = input.value;
    });
    return p;
  }

  /* ----------------------------------------------------------- 事件绑定 */
  function addChip(kind) {
    syncConfigFromDom();
    var input = $(kind === "subject" ? "#newSubject" : "#newFixed");
    var value = input ? input.value.trim() : "";
    if (!value) {
      toast("请先输入内容", true);
      return;
    }
    if (kind === "subject") state.draft.rotation.subjects.push(value);
    else state.draft.rotation.fixed_tasks.push(value);
    paint();
    scheduleConfigSave();
  }

  function readChipOrder(boxId) {
    var box = document.getElementById(boxId);
    if (!box) return null;
    var names = [];
    box.querySelectorAll(".chip .chip-name").forEach(function (n) {
      names.push(n.textContent);
    });
    return names;
  }

  function syncChipOrder() {
    var subjects = readChipOrder("#subjectsBox");
    if (subjects) state.draft.rotation.subjects = subjects;
    var fixed = readChipOrder("#fixedBox");
    if (fixed) state.draft.rotation.fixed_tasks = fixed;
    paint();
    scheduleConfigSave();
  }

  var configSaveTimer = null;
  function scheduleConfigSave() {
    if (state.view !== "config") return;
    clearTimeout(configSaveTimer);
    configSaveTimer = setTimeout(saveConfig, 600);
  }

  function saveConfig() {
    var plan = syncConfigFromDom();
    api("/api/plan", { method: "PUT", body: { plan: plan } })
      .then(function (res) {
        state.data = res;
        state.draft = clone(res.plan);
        toast("已自动保存");
      })
      .catch(function (err) {
        toast(err.message, true);
      });
  }

  function onViewClick(event) {
    var el = event.target.closest("[data-action]");
    if (!el) return;
    var action = el.dataset.action;
    var index = num(el.dataset.index);

    if (action === "download-rotation") {
      download(
        "学习内容轮转（" + state.data.rotation.date + "）.txt",
        withEol($("#rotationText").textContent),
      );
      toast("已导出轮转 txt");
    } else if (action === "bump") {
      var bumpTask = el.dataset.task,
        delta = num(el.dataset.delta);
      var row = $$("#view .cur-input").filter(function (input) {
        return input.dataset.task === bumpTask;
      })[0];
      if (!row) return;
      row.value = Math.max(0, num(row.value) + delta);
      saveCurInput(row);
    } else if (action === "load-logs") {
      loadLogs();
      toast("日志已刷新");
    } else if (action === "export-progress") {
      api("/api/progress/text?date=" + state.refDate)
        .then(function (res) {
          download(
            "学习内容进度（" + state.refDate + "）.txt",
            withEol(res.text),
          );
          toast("已导出进度 txt");
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    } else if (
      action === "week-prev" ||
      action === "week-next" ||
      action === "week-now"
    ) {
      if (action === "week-now") {
        state.weekStart = null;
      } else {
        var base =
          state.weekStart || (state.week ? state.week.start : state.refDate);
        state.weekStart = addDays(base, action === "week-prev" ? -7 : 7);
      }
      state.week = null;
      loadWeek();
    } else if (action === "week-open") {
      state.refDate = el.dataset.date;
      api("/api/state?date=" + state.refDate)
        .then(function (data) {
          state.data = data;
          state.draft = clone(data.plan);
          state.view = "rotation";
          window.location.hash = "rotation";
          paint();
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    } else if (action === "sync-pull" || action === "sync-push") {
      runSync(action === "sync-push" ? "push" : "pull");
    } else if (action === "clear-slotlogs") {
      if (!window.confirm("确定清空全部时间段记录？任务与配置不受影响。"))
        return;
      api("/api/slot-logs", { method: "DELETE" })
        .then(function () {
          toast("时间段记录已清空");
          loadState();
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    } else if (action === "clear-logs") {
      if (!window.confirm("确定清空全部操作日志？")) return;
      api("/api/logs", { method: "DELETE" })
        .then(function () {
          toast("日志已清空");
          loadLogs();
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    } else if (action === "add-task") {
      syncConfigFromDom();
      state.draft.tasks.push({
        name: "新任务",
        total: 100,
        category: "",
        current: 0,
        note: "",
        start: "",
        end: "",
      });
      paint();
      scheduleConfigSave();
    } else if (action === "del-task") {
      syncConfigFromDom();
      state.draft.tasks.splice(index, 1);
      paint();
      scheduleConfigSave();
    } else if (action === "add-subject" || action === "add-fixed") {
      addChip(action === "add-subject" ? "subject" : "fixed");
    } else if (action === "del-subject") {
      syncConfigFromDom();
      state.draft.rotation.subjects.splice(index, 1);
      paint();
      scheduleConfigSave();
    } else if (action === "del-fixed") {
      syncConfigFromDom();
      state.draft.rotation.fixed_tasks.splice(index, 1);
      paint();
      scheduleConfigSave();
    } else if (action === "clear-history") {
      if (!window.confirm("确定清空全部进度打点历史？")) return;
      api("/api/history", { method: "DELETE" })
        .then(function () {
          toast("历史已清空");
          loadState();
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    } else if (action === "change-password") {
      api("/api/auth/password", {
        method: "POST",
        body: { old: $("#pwOld").value, new: $("#pwNew").value },
      })
        .then(function (res) {
          var done = res.protected ? "密码已更新" : "已关闭密码";
          toast(done);
          // 改完直接清空两个输入框，结果只在上方提示
          $("#pwOld").value = "";
          $("#pwNew").value = "";
          var msg = $("#pwMsg");
          if (msg) {
            msg.textContent = done;
            msg.classList.remove("hidden");
          }
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    } else if (action === "logout") {
      logout();
    } else if (action === "bind-send-code") {
      var target = $("#bindEmail").value.trim();
      if (!target || target.indexOf("@") < 1) {
        toast("请先填写正确的邮箱地址", true);
        return;
      }
      var codeBtn = event.target.closest("[data-action]");
      codeBtn.disabled = true;
      var label = codeBtn.textContent;
      codeBtn.textContent = "发送中…";
      fetch("/api/auth/email-code", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ purpose: "bind", email: target }),
      })
        .then(function (r) {
          return r.json().catch(function () {
            return {};
          });
        })
        .then(function (data) {
          if (data.ok) {
            toast(data.message || "验证码已发送");
            var left = 60;
            codeBtn.textContent = left + " 秒后重发";
            var timer = setInterval(function () {
              left -= 1;
              if (left <= 0) {
                clearInterval(timer);
                codeBtn.disabled = false;
                codeBtn.textContent = label;
              } else {
                codeBtn.textContent = left + " 秒后重发";
              }
            }, 1000);
          } else {
            toast(data.error || "发送失败，请稍后再试", true);
            codeBtn.disabled = false;
            codeBtn.textContent = label;
          }
        })
        .catch(function () {
          toast("网络异常，请稍后再试", true);
          codeBtn.disabled = false;
          codeBtn.textContent = label;
        });
    } else if (action === "bind-email-submit") {
      api("/api/auth/bind-email", {
        method: "POST",
        body: {
          email: $("#bindEmail").value.trim(),
          code: $("#bindCode").value.trim(),
        },
      })
        .then(function (res) {
          var done = res.message || "邮箱已绑定";
          toast(done);
          // 绑定/换绑成功后：两个输入框直接清空，结果只在上方提示，不回填新邮箱
          var emailInput = $("#bindEmail");
          var codeInput = $("#bindCode");
          if (emailInput) emailInput.value = "";
          if (codeInput) codeInput.value = "";
          var msg = $("#emailBindMsg");
          if (msg) {
            msg.textContent = done;
            msg.classList.remove("hidden");
          }
          // 不重新渲染：避免把新邮箱回填到界面上，结果只在上方提示
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    } else if (action === "new-user") {
      var name = window.prompt("新账号的用户名");
      if (!name) return;
      var pw = window.prompt("给 " + name + " 设置密码（至少 6 位）");
      if (!pw) return;
      api("/api/admin/user", {
        method: "POST",
        body: { action: "create", username: name.trim(), password: pw },
      })
        .then(function (res) {
          toast("已创建 " + name);
          paint();
          loadUsers();
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    } else if (
      action === "user-toggle" ||
      action === "user-delete" ||
      action === "user-reset" ||
      action === "user-role" ||
      action === "user-email"
    ) {
      var uid = num(el.dataset.id);
      var body = { id: uid };
      if (action === "user-toggle") {
        body.action = el.dataset.disabled === "1" ? "disable" : "enable";
      } else if (action === "user-delete") {
        if (!window.confirm("删除该账号及其全部学习数据？不可恢复。")) return;
        body.action = "delete";
      } else if (action === "user-reset") {
        var np = window.prompt("设置新的密码（至少 6 位）");
        if (!np) return;
        body.action = "reset";
        body.password = np;
      } else if (action === "user-email") {
        var em = window.prompt("设置绑定邮箱（留空表示解绑）", el.dataset.email || "");
        if (em === null) return;
        body.action = "email";
        body.email = em.trim();
      } else {
        body.action = "role";
        body.role = el.dataset.role;
      }
      api("/api/admin/user", { method: "POST", body: body })
        .then(function () {
          toast("已完成");
          loadUsers();
        })
        .catch(function (err) {
          toast(err.message, true);
        });
    }
  }

  function boot() {
    var hash = (window.location.hash || "").replace("#", "");
    if (VIEW_META[hash]) state.view = hash;

    $$("[data-view]").forEach(function (a) {
      a.addEventListener("click", function () {
        setView(a.dataset.view);
      });
    });
    window.addEventListener("hashchange", function () {
      var next = (window.location.hash || "").replace("#", "");
      if (VIEW_META[next] && next !== state.view) {
        setView(next);
      }
    });
    $("#refreshBtn").addEventListener("click", function () {
      loadState().then(function () {
        toast("已刷新");
      });
    });
    $("#datePicker").addEventListener("change", function () {
      state.refDate = $("#datePicker").value || todayISO();
      state.series = null;
      loadState().catch(function (err) {
        toast(err.message, true);
      });
    });
    $("#view").addEventListener("click", onViewClick);
    $("#view").addEventListener("dragstart", function (event) {
      var chip = event.target.closest(".chip[draggable]");
      if (!chip) return;
      draggedChip = chip;
      chip.classList.add("dragging");
      try {
        event.dataTransfer.setData("text/plain", "");
      } catch (err) {
        /* 忽略 */
      }
    });
    $("#view").addEventListener("dragover", function (event) {
      if (!draggedChip) return;
      var chip = event.target.closest(".chip[draggable]");
      if (!chip || chip === draggedChip) return;
      event.preventDefault();
      var rect = chip.getBoundingClientRect();
      var box = chip.parentElement;
      if (event.clientY < rect.top + rect.height / 2) {
        box.insertBefore(draggedChip, chip);
      } else {
        box.insertBefore(draggedChip, chip.nextSibling);
      }
    });
    $("#view").addEventListener("dragend", function () {
      if (!draggedChip) return;
      draggedChip.classList.remove("dragging");
      draggedChip = null;
      syncChipOrder();
    });
    $("#view").addEventListener("change", function (event) {
      var target = event.target;
      if (target.id === "seriesTask") {
        state.seriesTask = target.value;
        state.series = null;
        loadSeries();
      } else if (target.classList && target.classList.contains("slot-note")) {
        saveSlotLog(target);
      } else if (target.classList && target.classList.contains("cur-input")) {
        saveCurInput(target);
      } else if (
        state.view === "config" &&
        (target.dataset.taskRow !== undefined ||
          [
            "cfgRotDaily",
            "cfgRotWeekend",
            "cfgSubPer",
            "cfgRound",
            "cfgRotBase",
          ].indexOf(target.id) >= 0)
      ) {
        scheduleConfigSave();
      }
    });
    $("#view").addEventListener("keydown", function (event) {
      if (event.key !== "Enter") return;
      if (event.target.id === "newSubject") {
        event.preventDefault();
        addChip("subject");
      }
      if (event.target.id === "newFixed") {
        event.preventDefault();
        addChip("fixed");
      }
      // 时段备注：Enter 直接保存（触发 blur → change → saveSlotLog）
      if (
        event.target.classList &&
        event.target.classList.contains("slot-note")
      ) {
        event.preventDefault();
        event.target.blur();
      }
      // 进度输入框：Enter 直接保存（触发 blur → change → saveCurInput）
      if (
        event.target.classList &&
        event.target.classList.contains("cur-input")
      ) {
        event.preventDefault();
        event.target.blur();
      }
    });

    $("#loginForm").addEventListener("submit", submitLogin);
    $("#loginCodeBtn").addEventListener("click", requestEmailCode);
    $("#loginSwitch").addEventListener("click", function (event) {
      var act = (event.target.dataset || {}).action;
      if (act === "to-register") applyLoginMode("register");
      if (act === "to-login") applyLoginMode("login");
      if (act === "to-forgot") applyLoginMode("forgot");
    });

    $("#datePicker").value = state.refDate;
    loadMailStatus();
    api("/api/auth/status")
      .then(function (res) {
        state.auth = res;
        if (!res.authed) {
          showLogin(res.needs_setup ? "setup" : "login");
          return null;
        }
        hideLogin();
        return loadState();
      })
      .catch(function (err) {
        $("#connPill").className = "pill bad";
        $("#connPill").lastElementChild.textContent = "连接失败";
        toast(err.message, true);
      });
    scheduleRefresh();
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
