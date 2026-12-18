"use strict";

const IS_CLOUD_MODE = window.APP_MODE === "cloud";
const CLOUD_PASSCODE_KEY = "shahin_pph_uni_passcode";
const CLOUD_GH_TOKEN_KEY = "shahin_pph_gh_token";

const state = {
  dashboard: null,
  encryptedBlob: null,
  cloudPasscode: null,
  cloudRefreshing: false,
  cloudRefreshTimer: null,
  emailEnabled: true,
  activeTab: "briefing",
  taskStatusFilter: "open",
  eventFilter: "upcoming",
  eventViewMode: localStorage.getItem("shahin_pph_event_view") || "list",
  calYear: new Date().getFullYear(),
  calMonth: new Date().getMonth(), // 0..11
  calSelectedDate: null, // YYYY-MM-DD
  expandedTasks: new Set(),
  loadingSummaries: new Set(),
  pollTimer: null,
  lastJobStatus: "idle",
};

const FILTER_LABELS = {
  inprogress: "Filter: Laufende Kurse",
  favourites: "Filter: Favoriten",
  all: "Filter: Alle Kurse",
};

function $(id) {
  return document.getElementById(id);
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function formatDateTime(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("de-AT", {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || data.message || `HTTP ${resp.status}`);
  }
  return data;
}

function switchTab(tabName) {
  if (IS_CLOUD_MODE && (tabName === "settings" || tabName === "logs")) {
    tabName = "briefing";
  }
  state.activeTab = tabName;
  document.querySelectorAll(".tab").forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
  });
  document.querySelectorAll(".mobile-nav-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    panel.classList.toggle("active", panel.id === `tab-${tabName}`);
  });
  if (!IS_CLOUD_MODE) {
    if (tabName === "settings") loadSettingsForm();
    if (tabName === "logs") loadLogs();
  }
}

function initTheme() {
  const saved = localStorage.getItem("moodle_briefing_theme");
  if (saved === "dark") {
    document.body.classList.add("dark");
    $("btnTheme").textContent = "☀️";
  }
  $("btnTheme").addEventListener("click", () => {
    const isDark = document.body.classList.toggle("dark");
    localStorage.setItem("moodle_briefing_theme", isDark ? "dark" : "light");
    $("btnTheme").textContent = isDark ? "☀️" : "🌙";
  });
}

function renderStatusAndSetup(data) {
  const st = data.status;
  const pill = $("sessionPill");

  if (IS_CLOUD_MODE) {
    pill.className = "status-pill pill-ok";
    pill.textContent = data.last_successful_run
      ? `☁️ Stand: ${formatDateTime(data.last_successful_run)}`
      : "☁️ Cloud-Modus aktiv";
    $("setupCard").classList.add("hidden");
  } else if (data.job && data.job.status === "running") {
    pill.className = "status-pill pill-warn";
    pill.textContent = "⏳ Vorgang läuft…";
  } else if (st.session_expired) {
    pill.className = "status-pill pill-danger";
    pill.textContent = "⚠️ Session abgelaufen";
  } else if (st.has_saved_profile) {
    pill.className = "status-pill pill-ok";
    pill.textContent = "● Moodle-Session aktiv";
  } else {
    pill.className = "status-pill pill-warn";
    pill.textContent = "🔑 Moodle-Login offen";
  }

  // Setup checklist (only in local mode)
  if (!IS_CLOUD_MODE) {
    state.emailEnabled = st.email_enabled !== false;
    updateEmailToggleUI(state.emailEnabled);
    const allReady = st.ai_configured && st.has_saved_profile && (st.email_configured || !state.emailEnabled);
    $("setupCard").classList.toggle("hidden", allReady);

    const toggleStep = (elId, done) => {
      const el = $(elId);
      el.classList.toggle("done", done);
      const badge = el.querySelector(".step-badge");
      if (done) badge.textContent = "✓";
    };
    toggleStep("stepAi", st.ai_configured);
    toggleStep("stepMoodle", st.has_saved_profile && !st.session_expired);
    toggleStep("stepEmail", st.email_configured);
  }

  // KPIs
  $("kpiCritical").textContent = data.kpis.critical_tasks;
  $("kpiOpenTasks").textContent = data.kpis.open_tasks;
  $("kpiTotalTasks").textContent = `Gesamt erfasst: ${data.kpis.tasks}`;
  $("kpiCourses").textContent = data.kpis.courses;
  $("kpiFilterLabel").textContent = FILTER_LABELS[st.course_filter] || "Filter: Laufend";
  $("kpiNews").textContent = data.kpis.announcements + data.kpis.materials;
  $("kpiLastRun").textContent = data.last_successful_run
    ? `Stand: ${formatDateTime(data.last_successful_run)}`
    : "Noch kein Scan";

  $("moodleDirectLink").href = `${data.moodle_base_url}/my/`;
}

function renderBriefing(briefing) {
  const container = $("briefingContainer");
  const meta = $("briefingMeta");

  if (!briefing) {
    meta.textContent = "";
    container.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">☀️</div>
        <h3>Noch kein Tages-Briefing erstellt</h3>
        <p>Logge dich einmalig über <strong>„🔑 Moodle Login“</strong> ein, hinterlege deinen Gemini API-Key in den Einstellungen und klicke auf <strong>„🔄 Jetzt aktualisieren“</strong>.</p>
      </div>`;
    return;
  }

  const mailBadge = briefing.email_sent ? "✉️ E-Mail gesendet" : "🖥️ Nur im Dashboard";
  meta.textContent = `${formatDateTime(briefing.created_at)} · ${mailBadge}`;

  const sections = briefing.sections || [];
  if (!sections.length) {
    container.innerHTML = `<div class="briefing-card"><pre>${escapeHtml(briefing.markdown_body)}</pre></div>`;
    return;
  }

  container.innerHTML = sections
    .map(
      (sec) => `
      <article class="briefing-card kind-${escapeHtml(sec.kind)}">
        <h3>${escapeHtml(sec.title)}</h3>
        <div class="briefing-body">${sec.html}</div>
      </article>`
    )
    .join("");
}

function renderBriefingHistory(history, activeId) {
  const sel = $("briefingHistorySelect");
  if (!history || !history.length) {
    sel.innerHTML = `<option value="">Noch kein Briefing vorhanden</option>`;
    return;
  }
  sel.innerHTML = history
    .map(
      (b) =>
        `<option value="${b.id}" ${b.id === activeId ? "selected" : ""}>${escapeHtml(
          b.subject
        )} (${formatDateTime(b.created_at)})</option>`
    )
    .join("");
}

function renderTasks(tasks, courses) {
  // Populate course dropdown preserving selection
  const courseSel = $("taskCourseFilter");
  const prevCourse = courseSel.value;
  courseSel.innerHTML =
    `<option value="">Alle Kurse</option>` +
    (courses || [])
      .map((c) => `<option value="${escapeHtml(c.course_id)}">${escapeHtml(c.name)}</option>`)
      .join("");
  courseSel.value = prevCourse;

  applyTaskFilters();
}

function applyTaskFilters() {
  const container = $("tasksContainer");
  if (!state.dashboard) return;

  const query = $("taskSearch").value.trim().toLowerCase();
  const courseId = $("taskCourseFilter").value;
  const statusMode = state.taskStatusFilter;

  const filtered = (state.dashboard.tasks || []).filter((t) => {
    if (courseId && t.course_id !== courseId) return false;
    if (query) {
      const hay = `${t.title} ${t.course_name} ${t.activity_type}`.toLowerCase();
      if (!hay.includes(query)) return false;
    }
    const st = (t.status || "").toLowerCase();
    if (statusMode === "open" && st === "abgegeben") return false;
    if (statusMode === "overdue" && st !== "überfällig") return false;
    if (statusMode === "done" && st !== "abgegeben") return false;
    return true;
  });

  if (!filtered.length) {
    container.innerHTML = `
      <div class="empty-state">
        <div class="empty-icon">✅</div>
        <h3>Keine passenden Aufgaben gefunden</h3>
        <p>Passe die Filter an oder starte oben einen neuen Moodle-Scan.</p>
      </div>`;
    return;
  }

  container.innerHTML = filtered
    .map((t) => {
      const stLower = (t.status || "").toLowerCase();
      let statusClass = "tag-open";
      if (stLower === "abgegeben") statusClass = "tag-done";
      else if (stLower === "überfällig") statusClass = "tag-overdue";

      const isExpanded = state.expandedTasks.has(t.task_key);
      const isLoading = state.loadingSummaries.has(t.task_key);
      const keyAttr = escapeHtml(t.task_key);

      const titleHtml = t.url
        ? `<a href="${escapeHtml(t.url)}" target="_blank" rel="noopener noreferrer" onclick="event.stopPropagation()">${escapeHtml(t.title)} ↗</a>`
        : escapeHtml(t.title);

      let detailsInner = "";
      if (isLoading) {
        detailsInner = `
          <div class="task-summary-loading">
            <span class="spinner"></span>
            <span>Lade Aufgabenstellung aus Moodle &amp; erstelle kurze KI-Zusammenfassung…</span>
          </div>`;
      } else if (t.summary_error) {
        detailsInner = `<div class="feedback-msg err">❌ ${escapeHtml(t.summary_error)}</div>`;
      } else if (t.ai_summary_html) {
        detailsInner = `<div class="task-summary-body">${t.ai_summary_html}</div>`;
      } else {
        detailsInner = `<div class="meta-text">Klicke auf „Neu erstellen“, um eine KI-Zusammenfassung zu laden.</div>`;
      }

      const rawBlock = t.description
        ? `
          <details class="task-raw-details">
            <summary>Originaltext aus Moodle anzeigen</summary>
            <div class="task-raw-text">${escapeHtml(t.description)}</div>
          </details>`
        : "";

      return `
        <div class="task-row ${isExpanded ? "expanded" : ""}" data-task-key="${keyAttr}">
          <div class="task-header">
            <button
              type="button"
              class="task-toggle-btn"
              title="Zusammenfassung auf-/zuklappen"
              aria-expanded="${isExpanded}"
              onclick="toggleTaskDetails('${keyAttr}')"
            >▸</button>
            <div class="task-main" onclick="toggleTaskDetails('${keyAttr}')">
              <div class="task-title">${titleHtml}</div>
              <div class="task-meta">
                <span>📚 ${escapeHtml(t.course_name)}</span>
                <span class="tag">${escapeHtml(t.activity_type)}</span>
                ${t.is_new ? '<span class="tag tag-new">NEU</span>' : ""}
              </div>
            </div>
            <div class="task-right">
              <span class="due-badge">⏰ ${escapeHtml(t.due_label)}</span>
              <span class="tag ${statusClass}">${escapeHtml(t.status)}</span>
            </div>
          </div>
          ${
            isExpanded
              ? `
            <div class="task-details">
              <div class="task-summary-box">
                <div class="task-summary-header">
                  <span>✨ KI-Zusammenfassung</span>
                  ${
                    IS_CLOUD_MODE
                      ? ""
                      : `<button
                          type="button"
                          class="btn btn-sm btn-secondary"
                          ${isLoading ? "disabled" : ""}
                          onclick="loadTaskSummary('${keyAttr}', true)"
                        >↻ Neu erstellen</button>`
                  }
                </div>
                ${detailsInner}
              </div>
              ${rawBlock}
              <div class="task-details-footer">
                <span class="meta-text">Fach: ${escapeHtml(t.course_name)}</span>
                ${
                  t.url
                    ? `<a href="${escapeHtml(t.url)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm btn-primary">In Moodle öffnen ↗</a>`
                    : ""
                }
              </div>
            </div>`
              : ""
          }
        </div>`;
    })
    .join("");
}

function toggleTaskDetails(taskKey) {
  if (state.expandedTasks.has(taskKey)) {
    state.expandedTasks.delete(taskKey);
    applyTaskFilters();
    return;
  }
  state.expandedTasks.add(taskKey);
  applyTaskFilters();

  const task = (state.dashboard?.tasks || []).find((t) => t.task_key === taskKey);
  if (!IS_CLOUD_MODE && task && !task.ai_summary_html && !state.loadingSummaries.has(taskKey)) {
    loadTaskSummary(taskKey, false);
  }
}

async function loadTaskSummary(taskKey, force = false) {
  if (state.loadingSummaries.has(taskKey)) return;
  const task = (state.dashboard?.tasks || []).find((t) => t.task_key === taskKey);
  if (!task) return;

  state.loadingSummaries.add(taskKey);
  task.summary_error = "";
  applyTaskFilters();

  try {
    const res = await apiFetch("/api/tasks/summarize", {
      method: "POST",
      body: JSON.stringify({ task_key: taskKey, force }),
    });
    task.ai_summary = res.summary || "";
    task.ai_summary_html = res.summary_html || "";
    if (res.description) task.description = res.description;
    if (res.status) task.status = res.status;
  } catch (err) {
    task.summary_error = err.message;
  } finally {
    state.loadingSummaries.delete(taskKey);
    applyTaskFilters();
  }
}

function renderCoursesAndNews(data) {
  const courses = data.courses || [];
  const anns = data.announcements || [];
  const mats = data.materials || [];

  $("coursesCountBadge").textContent = courses.length;
  $("annsCountBadge").textContent = anns.length;
  $("matsCountBadge").textContent = mats.length;

  $("coursesList").innerHTML = courses.length
    ? courses
        .map(
          (c) => `
          <div class="list-item">
            <div class="list-item-title">
              <a href="${escapeHtml(c.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(c.name)} ↗</a>
            </div>
            ${c.category ? `<div class="list-item-sub">${escapeHtml(c.category)}</div>` : ""}
          </div>`
        )
        .join("")
    : `<p class="meta-text">Noch keine Kurse geladen.</p>`;

  $("announcementsList").innerHTML = anns.length
    ? anns
        .map(
          (a) => `
          <div class="list-item">
            <div class="list-item-title">
              <a href="${escapeHtml(a.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(a.title)} ↗</a>
              ${a.is_new ? '<span class="tag tag-new">NEU</span>' : ""}
            </div>
            <div class="list-item-sub">
              ${escapeHtml(a.course_name)} · ${escapeHtml(a.forum_name)} · ${escapeHtml(a.published_label)}
            </div>
            ${a.snippet ? `<div class="list-item-snippet">${escapeHtml(a.snippet)}</div>` : ""}
          </div>`
        )
        .join("")
    : `<p class="meta-text">Keine aktuellen Forenbeiträge gefunden.</p>`;

  $("materialsList").innerHTML = mats.length
    ? mats
        .map(
          (m) => `
          <div class="list-item">
            <div class="list-item-title">
              <a href="${escapeHtml(m.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(m.title)} ↗</a>
              ${m.is_new ? '<span class="tag tag-new">NEU</span>' : ""}
            </div>
            <div class="list-item-sub">
              ${escapeHtml(m.course_name)} · ${escapeHtml(m.resource_type)}
            </div>
          </div>`
        )
        .join("")
    : `<p class="meta-text">Noch keine Materialien erfasst.</p>`;
}

function renderRuns(runs) {
  const wrap = $("runsTableContainer");
  if (!runs || !runs.length) {
    wrap.innerHTML = `<p class="meta-text">Noch keine Durchläufe protokolliert.</p>`;
    return;
  }
  wrap.innerHTML = `
    <table>
      <thead>
        <tr>
          <th>Zeitpunkt</th>
          <th>Status</th>
          <th>Kurse</th>
          <th>Aufgaben</th>
          <th>Foren</th>
          <th>Materialien</th>
          <th>Hinweis</th>
        </tr>
      </thead>
      <tbody>
        ${runs
          .map((r) => {
            const cls = r.status === "ok" ? "tag-done" : "tag-overdue";
            return `
              <tr>
                <td>${formatDateTime(r.ran_at)}</td>
                <td><span class="tag ${cls}">${escapeHtml(r.status)}</span></td>
                <td>${r.courses_count}</td>
                <td>${r.tasks_count}</td>
                <td>${r.announcements_count}</td>
                <td>${r.materials_count}</td>
                <td>${escapeHtml(r.notes || "")}</td>
              </tr>`;
          })
          .join("")}
      </tbody>
    </table>`;
}

function renderJobBanner(job) {
  const banner = $("jobBanner");
  const spinner = $("jobSpinner");
  const icon = $("jobIcon");
  const title = $("jobTitle");
  const msg = $("jobMessage");
  const actions = $("jobActions");

  const running = (job && job.status === "running") || state.cloudRefreshing;
  $("btnLogin").disabled = running;
  $("btnScan").disabled = running;
  $("btnScanEmail").disabled = running;
  if ($("btnCloudRefresh")) $("btnCloudRefresh").disabled = running;
  if ($("btnScanEvents")) $("btnScanEvents").disabled = running;
  if ($("btnForceEvents")) $("btnForceEvents").disabled = running;
  if ($("btnPhOnlineLogin")) $("btnPhOnlineLogin").disabled = running;
  if ($("btnPhOnlineSync")) $("btnPhOnlineSync").disabled = running;

  if (!job || job.status === "idle") {
    // Also surface session_expired if last scheduled run expired
    if (state.dashboard && state.dashboard.status.session_expired) {
      banner.className = "job-banner is-session_expired";
      spinner.classList.add("hidden");
      icon.classList.remove("hidden");
      icon.textContent = "⚠️";
      title.textContent = "Moodle-Session abgelaufen";
      msg.textContent = "Bitte melde dich erneut über den Button an, damit der nächste automatische Scan wieder funktioniert.";
      actions.innerHTML = `<button class="btn btn-sm btn-primary" onclick="triggerLogin()">🔑 Session neu anmelden</button>`;
      return;
    }
    banner.classList.add("hidden");
    return;
  }

  banner.className = `job-banner is-${job.status}`;
  actions.innerHTML = "";

  if (job.status === "running") {
    spinner.classList.remove("hidden");
    icon.classList.add("hidden");
    title.textContent =
      job.action === "login"
        ? "Moodle-Login aktiv"
        : job.action === "phonline"
        ? "PH-Online Prüfungen werden geprüft…"
        : job.action === "scan_events"
        ? "Tiefenanalyse aller Kurse & Dateien läuft…"
        : job.action === "cloud_refresh"
        ? "Cloud-Scan läuft (Moodle, Termine & PH-Online)…"
        : "Moodle-Scan läuft…";
    msg.textContent = job.message || "Bitte warten…";
    if (job.link_url) {
      actions.innerHTML = `<a href="${escapeHtml(job.link_url)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm btn-secondary">${escapeHtml(job.link_label || "Auf GitHub ansehen ↗")}</a>`;
    }
  } else if (job.status === "done") {
    spinner.classList.add("hidden");
    icon.classList.remove("hidden");
    icon.textContent = "✅";
    title.textContent = "Abgeschlossen";
    msg.textContent = job.message || "Vorgang erfolgreich beendet.";
  } else if (job.status === "session_expired") {
    spinner.classList.add("hidden");
    icon.classList.remove("hidden");
    icon.textContent = "⚠️";
    title.textContent = "Bitte Session neu anmelden";
    msg.textContent = job.message;
    actions.innerHTML = `<button class="btn btn-sm btn-primary" onclick="triggerLogin()">🔑 Moodle Login starten</button>`;
  } else {
    spinner.classList.add("hidden");
    icon.classList.remove("hidden");
    icon.textContent = "❌";
    title.textContent = "Fehler";
    msg.textContent = job.message || "Unbekannter Fehler (siehe Protokoll).";
    if (IS_CLOUD_MODE) {
      actions.innerHTML = job.link_url
        ? `<a href="${escapeHtml(job.link_url)}" target="_blank" rel="noopener noreferrer" class="btn btn-sm btn-secondary">${escapeHtml(job.link_label || "Auf GitHub prüfen ↗")}</a>`
        : `<button class="btn btn-sm btn-secondary" onclick="openCloudRefreshModal()">⚙️ Optionen öffnen</button>`;
    } else {
      actions.innerHTML = `<button class="btn btn-sm btn-secondary" onclick="switchTab('logs')">Protokoll öffnen</button>`;
    }
  }
}

function applyDashboardData(data) {
  state.dashboard = data;
  renderStatusAndSetup(data);
  renderBriefing(data.latest_briefing);
  renderBriefingHistory(
    data.briefing_history,
    data.latest_briefing ? data.latest_briefing.id : null
  );
  renderEvents(data.events || [], data.courses || [], data.events_meta || {});
  renderTasks(data.tasks, data.courses);
  renderCoursesAndNews(data);
  renderRuns(data.runs);
  renderJobBanner(data.job);
}

const MONTHS_SHORT_DE = ["JÄN", "FEB", "MÄR", "APR", "MAI", "JUN", "JUL", "AUG", "SEP", "OKT", "NOV", "DEZ"];
const MONTHS_FULL_DE = [
  "Jänner", "Februar", "März", "April", "Mai", "Juni",
  "Juli", "August", "September", "Oktober", "November", "Dezember",
];
const WEEKDAYS_SHORT_DE = ["So", "Mo", "Di", "Mi", "Do", "Fr", "Sa"];

function categoryClass(cat) {
  const c = (cat || "").toLowerCase();
  if (c.includes("prüfung") || c.includes("pruefung")) return "cat-pruefung";
  if (c.includes("abgabe")) return "cat-abgabe";
  if (c.includes("arbeitsauftrag")) return "cat-arbeitsauftrag";
  if (c.includes("präsentation") || c.includes("praesentation")) return "cat-praesentation";
  if (c.includes("hospitation") || c.includes("anmeldung")) return "cat-hospitation";
  return "cat-einheit";
}

function categoryIcon(cat) {
  const c = (cat || "").toLowerCase();
  if (c.includes("prüfung") || c.includes("pruefung")) return "🔴";
  if (c.includes("abgabe")) return "📝";
  if (c.includes("arbeitsauftrag")) return "🛠️";
  if (c.includes("präsentation") || c.includes("praesentation")) return "🎤";
  if (c.includes("anmeldung")) return "📌";
  if (c.includes("hospitation")) return "🏫";
  return "📅";
}

function renderEvents(events, courses, meta) {
  const sel = $("eventCourseFilter");
  const prev = sel.value;
  sel.innerHTML =
    `<option value="">Alle Fächer</option>` +
    (courses || [])
      .map((c) => `<option value="${escapeHtml(c.course_id)}">${escapeHtml(c.name)}</option>`)
      .join("");
  sel.value = prev;

  const metaBar = $("eventsMetaBar");
  const phConnected = Boolean(state.dashboard?.status?.has_phonline_credentials);
  if ($("btnPhOnlineSync") && !IS_CLOUD_MODE) {
    $("btnPhOnlineSync").classList.toggle("hidden", !phConnected);
  }
  if ($("btnPhOnlineLogin") && !IS_CLOUD_MODE) {
    $("btnPhOnlineLogin").textContent = phConnected ? "🎓 PH-Online neu verbinden" : "🎓 PH-Online verbinden";
  }

  const parts = [];
  if (meta && meta.last_deep_scan_at) {
    parts.push(
      `📊 ${meta.total_events_count || events.length} Termine aus ${meta.analyzed_sources_count || 0} Dokumenten & Seiten`
    );
  }
  if (meta && meta.phonline_last_sync) {
    parts.push(
      `🎓 PH-Online aktiv: ${meta.phonline_exam_count || 0} angemeldete Prüfung(en) (Stand: ${formatDateTime(meta.phonline_last_sync)})`
    );
  } else {
    parts.push("🎓 PH-Online noch nicht verbunden (zeigt aktuell alle möglichen Prüfungstermine aus Moodle)");
  }
  metaBar.textContent = parts.join(" · ");

  applyEventFilters();
}

function setEventViewMode(mode) {
  state.eventViewMode = mode === "calendar" ? "calendar" : "list";
  localStorage.setItem("shahin_pph_event_view", state.eventViewMode);
  document.querySelectorAll("#eventViewSwitch .view-switch-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === state.eventViewMode);
  });
  $("eventsContainer").classList.toggle("hidden", state.eventViewMode !== "list");
  $("calendarViewContainer").classList.toggle("hidden", state.eventViewMode !== "calendar");
  applyEventFilters();
}

function getUnifiedFilteredEvents() {
  if (!state.dashboard) return [];
  const events = state.dashboard.events || [];
  const query = $("eventSearch").value.trim().toLowerCase();
  const courseId = $("eventCourseFilter").value;
  const mode = state.eventFilter;

  const today = new Date();
  today.setHours(0, 0, 0, 0);

  return events.filter((ev) => {
    if (courseId && ev.course_id !== courseId) return false;
    if (query) {
      const hay = `${ev.title} ${ev.course_name} ${ev.category} ${ev.what_i_need} ${ev.description} ${ev.location} ${ev.source_name}`.toLowerCase();
      if (!hay.includes(query)) return false;
    }

    let evDate = null;
    if (ev.date_iso) {
      const parsed = new Date(ev.date_iso.length === 10 ? `${ev.date_iso}T00:00:00` : ev.date_iso);
      if (!Number.isNaN(parsed.getTime())) evDate = parsed;
    }
    const isPast = evDate !== null && evDate < today;

    // In calendar view, show past months too when user browses back, unless category-filtered
    const hidePast = state.eventViewMode === "list";
    if (mode === "upcoming" && hidePast && isPast) return false;
    if (mode === "exams") {
      if (hidePast && isPast) return false;
      const cat = (ev.category || "").toLowerCase();
      if (!cat.includes("prüfung") && !cat.includes("pruefung")) return false;
    }
    if (mode === "submissions") {
      if (hidePast && isPast) return false;
      const cat = (ev.category || "").toLowerCase();
      if (!cat.includes("abgabe") && !cat.includes("arbeitsauftrag")) return false;
    }
    if (mode === "other") {
      if (hidePast && isPast) return false;
      const cat = (ev.category || "").toLowerCase();
      if (
        cat.includes("prüfung") ||
        cat.includes("pruefung") ||
        cat.includes("abgabe") ||
        cat.includes("arbeitsauftrag")
      ) {
        return false;
      }
    }
    return true;
  });
}

function renderEventCardHtml(ev, dayNum, monthShort, weekday, isPast) {
  const catCls = categoryClass(ev.category);
  const icon = categoryIcon(ev.category);
  const sourceHtml = ev.source_url
    ? `<a href="${escapeHtml(ev.source_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(ev.source_name || "Moodle öffnen")} ↗</a>`
    : escapeHtml(ev.source_name || "Moodle");

  return `
    <article class="event-card ${isPast ? "is-past" : ""}">
      <div class="event-date-tile ${catCls}">
        <span class="event-day">${escapeHtml(dayNum)}</span>
        <span class="event-month">${escapeHtml(monthShort)}</span>
        ${weekday ? `<span class="event-weekday">${escapeHtml(weekday)}</span>` : ""}
      </div>
      <div class="event-body">
        <div class="event-top">
          <div class="event-title">${escapeHtml(ev.title)}</div>
          <span class="tag">${icon} ${escapeHtml(ev.category)}</span>
        </div>
        <div class="event-meta">
          <span>📚 <strong>${escapeHtml(ev.course_name)}</strong></span>
          <span>📅 ${escapeHtml(ev.date_label)}</span>
          ${ev.time_label ? `<span>⏰ ${escapeHtml(ev.time_label)}</span>` : ""}
          ${ev.location ? `<span>📍 ${escapeHtml(ev.location)}</span>` : ""}
        </div>
        ${ev.description ? `<p class="event-desc">${escapeHtml(ev.description)}</p>` : ""}
        <div class="event-need-box">
          <strong>🎒 Was ich dafür brauche:</strong> ${escapeHtml(ev.what_i_need || "Keine besonderen Unterlagen angegeben.")}
        </div>
        <div class="event-source">📎 Quelle: ${sourceHtml}</div>
      </div>
    </article>`;
}

function renderCalendarView(filteredEvents) {
  const shell = $("calendarViewContainer");
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const todayIso = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, "0")}-${String(today.getDate()).padStart(2, "0")}`;

  // Index events by YYYY-MM-DD and count per YYYY-MM for quick-jump month chips
  const byDate = new Map();
  const monthCounts = new Map();
  for (const ev of filteredEvents) {
    if (!ev.date_iso || ev.date_iso.length < 10) continue;
    const key = ev.date_iso.slice(0, 10);
    if (!byDate.has(key)) byDate.set(key, []);
    byDate.get(key).push(ev);

    const ym = key.slice(0, 7);
    monthCounts.set(ym, (monthCounts.get(ym) || 0) + 1);
  }

  const year = state.calYear;
  const month = state.calMonth;
  const firstOfMonth = new Date(year, month, 1);
  const daysInMonth = new Date(year, month + 1, 0).getDate();
  // Monday = 0 ... Sunday = 6
  const startOffset = (firstOfMonth.getDay() + 6) % 7;

  // Quick-jump chips for months containing events
  const sortedMonths = Array.from(monthCounts.keys()).sort();
  const quickChipsHtml = sortedMonths
    .map((ym) => {
      const [yStr, mStr] = ym.split("-");
      const yNum = parseInt(yStr, 10);
      const mIdx = parseInt(mStr, 10) - 1;
      const isCur = yNum === year && mIdx === month;
      return `<button type="button" class="chip ${isCur ? "active" : ""}" onclick="jumpCalendarMonth(${yNum}, ${mIdx})">${MONTHS_SHORT_DE[mIdx]} ${yNum} (${monthCounts.get(ym)})</button>`;
    })
    .join("");

  // Build 35 or 42 cells for the month grid
  const totalCells = Math.ceil((startOffset + daysInMonth) / 7) * 7;
  let cellsHtml = "";
  for (let idx = 0; idx < totalCells; idx++) {
    const dayOffset = idx - startOffset + 1;
    const cellDate = new Date(year, month, dayOffset);
    const cYear = cellDate.getFullYear();
    const cMonth = cellDate.getMonth();
    const cDay = cellDate.getDate();
    const iso = `${cYear}-${String(cMonth + 1).padStart(2, "0")}-${String(cDay).padStart(2, "0")}`;
    const isOther = cMonth !== month;
    const isToday = iso === todayIso;
    const isSelected = iso === state.calSelectedDate;
    const dayEvents = byDate.get(iso) || [];

    const pillsHtml = dayEvents
      .slice(0, 3)
      .map(
        (ev) =>
          `<div class="cal-pill ${categoryClass(ev.category)}" title="${escapeHtml(ev.title)} (${escapeHtml(ev.course_name)})">${categoryIcon(ev.category)} ${escapeHtml(ev.course_name)}</div>`
      )
      .join("") + (dayEvents.length > 3 ? `<div class="cal-pill">+${dayEvents.length - 3} weitere</div>` : "");

    const dotsHtml = dayEvents
      .slice(0, 5)
      .map((ev) => `<span class="cal-dot ${categoryClass(ev.category)}"></span>`)
      .join("");

    cellsHtml += `
      <button type="button" class="cal-cell ${isOther ? "is-other-month" : ""} ${isToday ? "is-today" : ""} ${isSelected ? "is-selected" : ""}" onclick="selectCalendarDate('${iso}')">
        <span class="cal-day-num">
          <span>${cDay}</span>
          ${isToday ? '<span class="cal-today-dot">Heute</span>' : ""}
        </span>
        ${dayEvents.length ? `<div class="cal-pills">${pillsHtml}</div><div class="cal-dots">${dotsHtml}</div>` : ""}
      </button>`;
  }

  // Detail panel below calendar: selected day OR all events of the currently displayed month
  let detailTitle = `📅 Alle Termine im ${MONTHS_FULL_DE[month]} ${year}`;
  let detailEvents = [];
  if (state.calSelectedDate) {
    const selD = new Date(`${state.calSelectedDate}T00:00:00`);
    detailTitle = `📅 ${WEEKDAYS_SHORT_DE[selD.getDay()]}, ${selD.toLocaleDateString("de-AT", { day: "2-digit", month: "long", year: "numeric" })}`;
    detailEvents = byDate.get(state.calSelectedDate) || [];
  } else {
    const ymPrefix = `${year}-${String(month + 1).padStart(2, "0")}`;
    detailEvents = filteredEvents.filter((ev) => (ev.date_iso || "").startsWith(ymPrefix));
  }

  let detailCardsHtml = "";
  if (detailEvents.length) {
    detailCardsHtml = `<div class="events-month-group">` + detailEvents
      .map((ev) => {
        const d = new Date(ev.date_iso.length === 10 ? `${ev.date_iso}T00:00:00` : ev.date_iso);
        const dayNum = String(d.getDate()).padStart(2, "0");
        const mShort = MONTHS_SHORT_DE[d.getMonth()];
        const wd = WEEKDAYS_SHORT_DE[d.getDay()];
        return renderEventCardHtml(ev, dayNum, mShort, wd, d < today);
      })
      .join("") + `</div>`;
  } else {
    detailCardsHtml = `<p class="meta-text">${
      state.calSelectedDate
        ? "An diesem Tag stehen keine Prüfungen, Abgaben oder Sondertermine an."
        : `Im ${MONTHS_FULL_DE[month]} ${year} stehen keine Einträge für diesen Filter an.`
    }</p>`;
  }

  const undatedEvents = filteredEvents.filter((ev) => !ev.date_iso || ev.date_iso.length < 10);
  const undatedSectionHtml = undatedEvents.length
    ? `
      <div class="calendar-day-detail">
        <div class="card-header">
          <h3>📌 Arbeitsaufträge ohne festes Kalenderdatum (${undatedEvents.length})</h3>
        </div>
        <div class="events-month-group">
          ${undatedEvents.map((ev) => renderEventCardHtml(ev, "📌", "AUFTRAG", "", false)).join("")}
        </div>
      </div>`
    : "";

  shell.innerHTML = `
    <div class="calendar-card">
      <div class="calendar-header">
        <div class="calendar-nav">
          <button type="button" class="btn btn-sm btn-secondary" onclick="shiftCalendarMonth(-1)" aria-label="Vorheriger Monat">◀</button>
          <h3 class="calendar-month-title">${MONTHS_FULL_DE[month]} ${year}</h3>
          <button type="button" class="btn btn-sm btn-secondary" onclick="shiftCalendarMonth(1)" aria-label="Nächster Monat">▶</button>
          <button type="button" class="btn btn-sm btn-secondary" onclick="jumpCalendarToday()">Heute</button>
        </div>
        <div class="calendar-quick-months">${quickChipsHtml}</div>
      </div>

      <div class="calendar-weekdays">
        <div class="calendar-weekday">Mo</div>
        <div class="calendar-weekday">Di</div>
        <div class="calendar-weekday">Mi</div>
        <div class="calendar-weekday">Do</div>
        <div class="calendar-weekday">Fr</div>
        <div class="calendar-weekday">Sa</div>
        <div class="calendar-weekday">So</div>
      </div>

      <div class="calendar-grid">${cellsHtml}</div>

      <div class="calendar-legend">
        <span class="legend-item"><span class="cal-dot cat-pruefung"></span> Prüfung</span>
        <span class="legend-item"><span class="cal-dot cat-abgabe"></span> Abgabe</span>
        <span class="legend-item"><span class="cal-dot cat-arbeitsauftrag"></span> Arbeitsauftrag</span>
        <span class="legend-item"><span class="cal-dot cat-praesentation"></span> Präsentation</span>
        <span class="legend-item"><span class="cal-dot cat-hospitation"></span> Anmeldung / Hospitation</span>
        <span class="legend-item"><span class="cal-dot"></span> Sondertermin</span>
      </div>
    </div>

    <div class="calendar-day-detail">
      <div class="card-header">
        <h3>${detailTitle}</h3>
        ${
          state.calSelectedDate
            ? `<button type="button" class="btn btn-sm btn-secondary" onclick="selectCalendarDate(null)">Ganzen Monat zeigen</button>`
            : ""
        }
      </div>
      ${detailCardsHtml}
    </div>
    ${undatedSectionHtml}`;
}

function shiftCalendarMonth(delta) {
  const d = new Date(state.calYear, state.calMonth + delta, 1);
  state.calYear = d.getFullYear();
  state.calMonth = d.getMonth();
  state.calSelectedDate = null;
  applyEventFilters();
}

function jumpCalendarMonth(year, month) {
  state.calYear = year;
  state.calMonth = month;
  state.calSelectedDate = null;
  applyEventFilters();
}

function jumpCalendarToday() {
  const now = new Date();
  state.calYear = now.getFullYear();
  state.calMonth = now.getMonth();
  state.calSelectedDate = null;
  applyEventFilters();
}

function selectCalendarDate(iso) {
  state.calSelectedDate = state.calSelectedDate === iso ? null : iso;
  applyEventFilters();
}

function applyEventFilters() {
  const container = $("eventsContainer");
  const calContainer = $("calendarViewContainer");
  if (!state.dashboard) return;

  // Sync switcher active states
  document.querySelectorAll("#eventViewSwitch .view-switch-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === state.eventViewMode);
  });
  container.classList.toggle("hidden", state.eventViewMode !== "list");
  calContainer.classList.toggle("hidden", state.eventViewMode !== "calendar");

  const events = state.dashboard.events || [];
  const filtered = getUnifiedFilteredEvents();

  if (state.eventViewMode === "calendar") {
    renderCalendarView(filtered);
    return;
  }

  const today = new Date();
  today.setHours(0, 0, 0, 0);

  if (!filtered.length) {
    if (!events.length) {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">📅</div>
          <h3>Noch keine Termine aus deinen Kursdokumenten analysiert</h3>
          <p>${
            IS_CLOUD_MODE
              ? "Beim nächsten automatischen Cloud-Lauf werden alle Kursdokumente automatisch analysiert."
              : "Klicke oben auf <strong>„🔍 Alle Kurse &amp; Dateien analysieren“</strong>, damit alle 18 Kurse (inkl. Excel, PDF, Word, PowerPoint, Ordner &amp; Textseiten) nach Terminen durchsucht werden."
          }</p>
        </div>`;
    } else {
      container.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">📅</div>
          <h3>Keine passenden Termine für diesen Filter</h3>
          <p>Wähle oben „Alle (inkl. vergangene)“ oder passe deine Suche an.</p>
        </div>`;
    }
    return;
  }

  // Group chronologically by month, keeping undated Arbeitsaufträge prominently at the top
  const UNDATED_GROUP = "📌 Arbeitsaufträge ohne festes Datum (zu erledigen)";
  const undatedEntries = [];
  const groups = new Map();
  for (const ev of filtered) {
    let groupLabel = UNDATED_GROUP;
    let dayNum = "📌";
    let monthShort = "AUFTRAG";
    let weekday = "";
    let isPast = false;

    if (ev.date_iso) {
      const d = new Date(ev.date_iso.length === 10 ? `${ev.date_iso}T00:00:00` : ev.date_iso);
      if (!Number.isNaN(d.getTime())) {
        groupLabel = `${MONTHS_FULL_DE[d.getMonth()]} ${d.getFullYear()}`;
        dayNum = String(d.getDate()).padStart(2, "0");
        monthShort = MONTHS_SHORT_DE[d.getMonth()];
        weekday = WEEKDAYS_SHORT_DE[d.getDay()];
        isPast = d < today;
      }
    }
    if (groupLabel === UNDATED_GROUP) {
      undatedEntries.push({ ev, dayNum, monthShort, weekday, isPast });
    } else {
      if (!groups.has(groupLabel)) groups.set(groupLabel, []);
      groups.get(groupLabel).push({ ev, dayNum, monthShort, weekday, isPast });
    }
  }

  let html = "";
  if (undatedEntries.length) {
    html += `<div class="events-month-group">`;
    html += `<div class="events-month-heading">${escapeHtml(UNDATED_GROUP)} (${undatedEntries.length})</div>`;
    for (const { ev, dayNum, monthShort, weekday, isPast } of undatedEntries) {
      html += renderEventCardHtml(ev, dayNum, monthShort, weekday, isPast);
    }
    html += `</div>`;
  }
  for (const [monthTitle, entries] of groups.entries()) {
    html += `<div class="events-month-group">`;
    html += `<div class="events-month-heading">${escapeHtml(monthTitle)} (${entries.length})</div>`;
    for (const { ev, dayNum, monthShort, weekday, isPast } of entries) {
      html += renderEventCardHtml(ev, dayNum, monthShort, weekday, isPast);
    }
    html += `</div>`;
  }

  container.innerHTML = html;
}

async function triggerDeepEventScan(force = false) {
  try {
    const job = await apiFetch("/api/actions/scan-events", {
      method: "POST",
      body: JSON.stringify({ force }),
    });
    renderJobBanner(job);
    startJobPolling();
  } catch (err) {
    renderJobBanner({ status: "error", message: err.message });
  }
}

function openPhOnlineModal() {
  $("inputPhPass").value = "";
  $("phOnlineModal").classList.remove("hidden");
  setTimeout(() => $("inputPhUser").focus(), 50);
}

function closePhOnlineModal() {
  $("inputPhPass").value = "";
  $("phOnlineModal").classList.add("hidden");
}

async function submitPhOnlineLogin(event) {
  event.preventDefault();
  const username = $("inputPhUser").value.trim();
  const password = $("inputPhPass").value;
  const remember = $("inputPhRemember").checked;
  if (!username || !password) return;
  closePhOnlineModal();
  try {
    const job = await apiFetch("/api/actions/phonline-login", {
      method: "POST",
      body: JSON.stringify({ username, password, remember, sync_cloud: remember }),
    });
    renderJobBanner(job);
    startJobPolling();
  } catch (err) {
    renderJobBanner({ status: "error", message: err.message });
  }
}

async function triggerPhOnlineSync() {
  try {
    const job = await apiFetch("/api/actions/phonline-sync", { method: "POST" });
    renderJobBanner(job);
    startJobPolling();
  } catch (err) {
    renderJobBanner({ status: "error", message: err.message });
  }
}

function b64ToBytes(b64) {
  const bin = atob(b64);
  const arr = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
  return arr;
}

async function decryptCloudBlob(blob, passcode) {
  const enc = new TextEncoder();
  const keyMaterial = await crypto.subtle.importKey(
    "raw",
    enc.encode(passcode),
    "PBKDF2",
    false,
    ["deriveKey"]
  );
  const aesKey = await crypto.subtle.deriveKey(
    {
      name: "PBKDF2",
      salt: b64ToBytes(blob.salt),
      iterations: blob.iter || 200000,
      hash: "SHA-256",
    },
    keyMaterial,
    { name: "AES-GCM", length: 256 },
    false,
    ["decrypt"]
  );
  const plainBuf = await crypto.subtle.decrypt(
    { name: "AES-GCM", iv: b64ToBytes(blob.iv) },
    aesKey,
    b64ToBytes(blob.ct)
  );
  return JSON.parse(new TextDecoder().decode(plainBuf));
}

function getCloudRepoInfo() {
  const st = state.dashboard?.status || {};
  return {
    repo: st.cloud_repo || "Shahin01X/Shahin-PPH-Uni",
    workflow: st.cloud_workflow || "daily_briefing.yml",
  };
}

function getSavedGhToken() {
  return (localStorage.getItem(CLOUD_GH_TOKEN_KEY) || "").trim();
}

function updateCloudRefreshButtons() {
  if (!IS_CLOUD_MODE) return;
  if ($("btnCloudRefresh")) $("btnCloudRefresh").classList.remove("hidden");
  if ($("btnCloudRefreshOptions")) {
    $("btnCloudRefreshOptions").classList.toggle("hidden", !getSavedGhToken());
  }
}

function openCloudRefreshModal() {
  const { repo, workflow } = getCloudRepoInfo();
  const wfUrl = `https://github.com/${repo}/actions/workflows/${workflow}`;
  if ($("linkGithubWorkflowSaved")) $("linkGithubWorkflowSaved").href = wfUrl;
  if ($("linkGithubWorkflowSetup")) $("linkGithubWorkflowSetup").href = wfUrl;

  const hasToken = Boolean(getSavedGhToken());
  $("cloudTokenSavedView").classList.toggle("hidden", !hasToken);
  $("cloudTokenSetupView").classList.toggle("hidden", hasToken);
  if ($("cloudTokenError")) $("cloudTokenError").classList.add("hidden");
  if ($("inputGhToken")) $("inputGhToken").value = "";
  $("cloudRefreshModal").classList.remove("hidden");
}

function closeCloudRefreshModal() {
  if ($("inputGhToken")) $("inputGhToken").value = "";
  $("cloudRefreshModal").classList.add("hidden");
}

function handleCloudRefreshClick() {
  if (state.cloudRefreshing) return;
  if (getSavedGhToken()) {
    triggerCloudWorkflow(false);
  } else {
    openCloudRefreshModal();
  }
}

async function submitCloudToken(event) {
  event.preventDefault();
  const token = ($("inputGhToken").value || "").trim();
  const errEl = $("cloudTokenError");
  errEl.classList.add("hidden");
  if (token.length < 20) {
    errEl.textContent = "❌ Bitte einen vollständigen GitHub-Token einfügen.";
    errEl.classList.remove("hidden");
    return;
  }
  localStorage.setItem(CLOUD_GH_TOKEN_KEY, token);
  updateCloudRefreshButtons();
  closeCloudRefreshModal();
  await triggerCloudWorkflow(false);
}

function clearCloudToken() {
  localStorage.removeItem(CLOUD_GH_TOKEN_KEY);
  updateCloudRefreshButtons();
  openCloudRefreshModal();
}

function formatElapsed(ms) {
  const secs = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

async function reloadCloudDataNow(showBanner = true) {
  const passcode = state.cloudPasscode || localStorage.getItem(CLOUD_PASSCODE_KEY);
  if (!passcode) {
    window.location.reload();
    return false;
  }
  try {
    const resp = await fetch(`./data.enc.json?t=${Date.now()}`, { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const blob = await resp.json();
    const data = await decryptCloudBlob(blob, passcode);
    state.encryptedBlob = blob;
    applyDashboardData(data);
    if (showBanner) {
      renderJobBanner({
        status: "done",
        message: `Aktuelle Daten geladen (Stand: ${formatDateTime(data.last_successful_run)}).`,
      });
    }
    return data;
  } catch (err) {
    if (showBanner) {
      renderJobBanner({
        status: "error",
        message: `Daten konnten nicht neu geladen werden: ${err.message}`,
      });
    }
    return null;
  }
}

async function waitForFreshCloudData(prevLastRun) {
  for (let attempt = 1; attempt <= 12; attempt++) {
    renderJobBanner({
      status: "running",
      action: "cloud_refresh",
      message: `Cloud-Scan fertig – lade neue Daten auf dein Handy… (${attempt}/12)`,
    });
    const fresh = await reloadCloudDataNow(false);
    if (fresh && fresh.last_successful_run && fresh.last_successful_run !== prevLastRun) {
      state.cloudRefreshing = false;
      renderJobBanner({
        status: "done",
        message: `Alles aktualisiert! Neuer Stand: ${formatDateTime(fresh.last_successful_run)}`,
      });
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 5000));
  }
  state.cloudRefreshing = false;
  const finalData = await reloadCloudDataNow(false);
  renderJobBanner({
    status: "done",
    message: finalData
      ? `Cloud-Lauf abgeschlossen (Stand: ${formatDateTime(finalData.last_successful_run)}).`
      : "Cloud-Lauf abgeschlossen – lade die Seite kurz neu, falls sich der Stand noch nicht geändert hat.",
  });
}

async function triggerCloudWorkflow(forceEvents = false) {
  if (state.cloudRefreshing) return;
  const token = getSavedGhToken();
  if (!token) {
    openCloudRefreshModal();
    return;
  }
  closeCloudRefreshModal();

  const { repo, workflow } = getCloudRepoInfo();
  const prevLastRun = state.dashboard?.last_successful_run || "";
  const startedAtMs = Date.now();
  const wfPageUrl = `https://github.com/${repo}/actions/workflows/${workflow}`;

  state.cloudRefreshing = true;
  renderJobBanner({
    status: "running",
    action: "cloud_refresh",
    message: forceEvents
      ? "Starte komplette Neuanalyse aller Kurse & Dateien in der GitHub-Cloud…"
      : "Starte Cloud-Scan (Moodle, Termine & PH-Online)…",
    link_url: wfPageUrl,
    link_label: "GitHub Actions ↗",
  });

  try {
    const resp = await fetch(
      `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/dispatches`,
      {
        method: "POST",
        headers: {
          Accept: "application/vnd.github+json",
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
          "X-GitHub-Api-Version": "2022-11-28",
        },
        body: JSON.stringify({
          ref: "main",
          inputs: {
            send_email: "false",
            force_events: forceEvents ? "true" : "false",
          },
        }),
      }
    );

    if (resp.status === 401 || resp.status === 403) {
      state.cloudRefreshing = false;
      renderJobBanner({
        status: "error",
        message:
          "GitHub-Token ungültig oder fehlendes Recht „Actions: Read and write“. Tippe rechts auf Optionen, um den Token zu erneuern.",
      });
      return;
    }
    if (!resp.ok) {
      const errJson = await resp.json().catch(() => ({}));
      throw new Error(errJson.message || `GitHub API HTTP ${resp.status}`);
    }
  } catch (err) {
    state.cloudRefreshing = false;
    renderJobBanner({
      status: "error",
      message: `Cloud-Scan konnte nicht gestartet werden: ${err.message}`,
    });
    return;
  }

  // Poll GitHub Actions run status every 8 seconds until deployed
  if (state.cloudRefreshTimer) clearInterval(state.cloudRefreshTimer);
  let activeRunId = null;
  let activeRunUrl = wfPageUrl;

  const checkRun = async () => {
    const elapsed = formatElapsed(Date.now() - startedAtMs);
    if (Date.now() - startedAtMs > 14 * 60 * 1000) {
      clearInterval(state.cloudRefreshTimer);
      state.cloudRefreshTimer = null;
      state.cloudRefreshing = false;
      renderJobBanner({
        status: "error",
        message: "Zeitüberschreitung beim Warten auf den Cloud-Lauf.",
        link_url: activeRunUrl,
        link_label: "Auf GitHub prüfen ↗",
      });
      return;
    }

    try {
      const url = activeRunId
        ? `https://api.github.com/repos/${repo}/actions/runs/${activeRunId}`
        : `https://api.github.com/repos/${repo}/actions/workflows/${workflow}/runs?event=workflow_dispatch&per_page=5`;
      const r = await fetch(url, {
        headers: {
          Accept: "application/vnd.github+json",
          Authorization: `Bearer ${token}`,
          "X-GitHub-Api-Version": "2022-11-28",
        },
        cache: "no-store",
      });
      if (!r.ok) return;
      const body = await r.json();

      let run = null;
      if (activeRunId) {
        run = body;
      } else {
        const runs = body.workflow_runs || [];
        run = runs.find((item) => new Date(item.created_at).getTime() >= startedAtMs - 20_000) || null;
        if (run) {
          activeRunId = run.id;
          activeRunUrl = run.html_url || wfPageUrl;
        }
      }

      if (!run) {
        renderJobBanner({
          status: "running",
          action: "cloud_refresh",
          message: `⏱️ ${elapsed} · Auftrag an GitHub übergeben, warte auf freien Cloud-Server…`,
          link_url: wfPageUrl,
          link_label: "GitHub Actions ↗",
        });
        return;
      }

      if (run.status === "completed") {
        clearInterval(state.cloudRefreshTimer);
        state.cloudRefreshTimer = null;
        if (run.conclusion === "success") {
          await waitForFreshCloudData(prevLastRun);
        } else {
          state.cloudRefreshing = false;
          renderJobBanner({
            status: "error",
            message: `Cloud-Scan wurde mit Status „${run.conclusion || "Fehler"}“ beendet.`,
            link_url: activeRunUrl,
            link_label: "Log auf GitHub ansehen ↗",
          });
        }
        return;
      }

      const phase =
        run.status === "queued"
          ? "In Warteschlange auf GitHub…"
          : "GitHub Cloud scannt Moodle, Termine & PH-Online (dauert ca. 2–4 Min.)…";
      renderJobBanner({
        status: "running",
        action: "cloud_refresh",
        message: `⏱️ ${elapsed} · ${phase}`,
        link_url: activeRunUrl,
        link_label: "Live auf GitHub ↗",
      });
    } catch (_) {
      // Keep polling gently on transient mobile network hiccups
    }
  };

  setTimeout(checkRun, 3500);
  state.cloudRefreshTimer = setInterval(checkRun, 8000);
}

async function loadCloudDashboard() {
  document.body.classList.add("cloud-mode");
  $("btnCloudLock").classList.remove("hidden");
  updateCloudRefreshButtons();
  try {
    const resp = await fetch(`./data.enc.json?t=${Date.now()}`, { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    state.encryptedBlob = await resp.json();
  } catch (err) {
    renderJobBanner({
      status: "error",
      message: "Verschlüsselte Daten konnten nicht geladen werden. Bitte später erneut versuchen.",
    });
    return;
  }

  const savedCode = localStorage.getItem(CLOUD_PASSCODE_KEY);
  if (savedCode) {
    try {
      const data = await decryptCloudBlob(state.encryptedBlob, savedCode);
      state.cloudPasscode = savedCode;
      $("cloudLockOverlay").classList.add("hidden");
      applyDashboardData(data);
      updateCloudRefreshButtons();
      return;
    } catch (_) {
      localStorage.removeItem(CLOUD_PASSCODE_KEY);
    }
  }
  $("cloudLockOverlay").classList.remove("hidden");
  setTimeout(() => $("inputCloudPasscode").focus(), 50);
}

async function handleCloudUnlock(event) {
  event.preventDefault();
  const passcode = $("inputCloudPasscode").value;
  const remember = $("inputCloudRemember").checked;
  const errEl = $("cloudLockError");
  errEl.classList.add("hidden");

  try {
    const data = await decryptCloudBlob(state.encryptedBlob, passcode);
    state.cloudPasscode = passcode;
    if (remember) {
      localStorage.setItem(CLOUD_PASSCODE_KEY, passcode);
    } else {
      localStorage.removeItem(CLOUD_PASSCODE_KEY);
    }
    $("inputCloudPasscode").value = "";
    $("cloudLockOverlay").classList.add("hidden");
    applyDashboardData(data);
    updateCloudRefreshButtons();
  } catch (_) {
    errEl.textContent = "❌ Falsches App-Passwort. Bitte erneut versuchen.";
    errEl.classList.remove("hidden");
  }
}

function lockCloudApp() {
  localStorage.removeItem(CLOUD_PASSCODE_KEY);
  state.cloudPasscode = null;
  state.dashboard = null;
  $("cloudLockOverlay").classList.remove("hidden");
  $("inputCloudPasscode").value = "";
  setTimeout(() => $("inputCloudPasscode").focus(), 50);
}

async function loadDashboard() {
  if (IS_CLOUD_MODE) {
    await loadCloudDashboard();
    return;
  }
  try {
    const data = await apiFetch("/api/dashboard");
    applyDashboardData(data);

    if (data.job && data.job.status === "running") {
      startJobPolling();
    }
  } catch (err) {
    console.error("Dashboard-Fehler:", err);
  }
}

function startJobPolling() {
  if (state.pollTimer) return;
  state.pollTimer = setInterval(async () => {
    try {
      const job = await apiFetch("/api/job");
      renderJobBanner(job);
      if (job.status !== "running") {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        await loadDashboard();
        if (state.activeTab === "logs") await loadLogs();
      }
    } catch (err) {
      console.error("Polling-Fehler:", err);
    }
  }, 1500);
}

function openLoginModal() {
  $("inputMoodlePass").value = "";
  $("loginModal").classList.remove("hidden");
  setTimeout(() => $("inputMoodleUser").focus(), 50);
}

function closeLoginModal() {
  $("inputMoodlePass").value = "";
  $("loginModal").classList.add("hidden");
}

async function submitCredentialLogin(event) {
  event.preventDefault();
  const username = $("inputMoodleUser").value.trim();
  const password = $("inputMoodlePass").value;
  const remember = $("inputRememberLogin").checked;
  if (!username || !password) return;
  closeLoginModal();
  try {
    const job = await apiFetch("/api/actions/login-credentials", {
      method: "POST",
      body: JSON.stringify({ username, password, remember }),
    });
    renderJobBanner(job);
    startJobPolling();
  } catch (err) {
    renderJobBanner({ status: "error", message: err.message });
  }
}

async function triggerBrowserLogin() {
  closeLoginModal();
  try {
    const job = await apiFetch("/api/actions/login", { method: "POST" });
    renderJobBanner(job);
    startJobPolling();
  } catch (err) {
    renderJobBanner({ status: "error", message: err.message });
  }
}

function triggerLogin() {
  openLoginModal();
}

async function triggerScan(sendEmail) {
  try {
    const job = await apiFetch("/api/actions/scan", {
      method: "POST",
      body: JSON.stringify({ send_email: sendEmail, visible: false }),
    });
    renderJobBanner(job);
    startJobPolling();
  } catch (err) {
    renderJobBanner({ status: "error", message: err.message });
  }
}

function updateEmailToggleUI(enabled) {
  const btn = $("btnToggleEmail");
  const hint = $("emailToggleHint");
  const wrap = $("emailFieldsWrap");
  const scanEmailBtn = $("btnScanEmail");
  if (btn) {
    btn.classList.toggle("is-on", enabled);
    btn.classList.toggle("is-off", !enabled);
    btn.setAttribute("aria-pressed", String(enabled));
    btn.textContent = enabled ? "✉️ E-Mails: AN" : "🔕 E-Mails: AUS";
  }
  if (hint) {
    hint.textContent = enabled
      ? "Automatische E-Mails sind aktiv. Klicke rechts auf den Button, um sie auszuschalten."
      : "E-Mail-Versand ist ausgeschaltet (lokal & Cloud). Deine Handy-App wird trotzdem weiter aktualisiert.";
  }
  if (wrap) {
    wrap.classList.toggle("fields-muted", !enabled);
  }
  if (scanEmailBtn && !IS_CLOUD_MODE) {
    scanEmailBtn.classList.toggle("hidden", !enabled);
  }
}

async function toggleEmailEnabled() {
  const btn = $("btnToggleEmail");
  const nextVal = !state.emailEnabled;
  btn.disabled = true;
  try {
    const res = await apiFetch("/api/settings/email-toggle", {
      method: "POST",
      body: JSON.stringify({ enabled: nextVal }),
    });
    state.emailEnabled = Boolean(res.email_enabled);
    updateEmailToggleUI(state.emailEnabled);
    showSettingsFeedback(`${state.emailEnabled ? "✉️" : "🔕"} ${res.message}`, true);
    await loadDashboard();
  } catch (err) {
    showSettingsFeedback(`❌ ${err.message}`, false);
  } finally {
    btn.disabled = false;
  }
}

async function loadSettingsForm() {
  try {
    const s = await apiFetch("/api/settings");
    state.emailEnabled = s.email_enabled !== false;
    updateEmailToggleUI(state.emailEnabled);
    $("inputGeminiKey").value = "";
    $("inputSmtpPass").value = "";
    $("badgeGeminiStatus").textContent = s.ai_configured
      ? `✅ Gespeichert (${s.gemini_api_key_masked})`
      : "⚠️ Noch nicht hinterlegt";
    $("badgeEmailStatus").textContent = s.email_configured
      ? `✅ Gespeichert (${s.smtp_app_password_masked})`
      : "⚠️ Noch nicht hinterlegt";
    $("inputGeminiModel").value = s.gemini_model || "gemini-4-hydrogen";
    $("inputCourseFilter").value = s.moodle_course_filter || "inprogress";
    $("inputLookback").value = s.lookback_hours || 48;
    $("inputEmailTo").value = s.email_to || "";
    $("inputSmtpUser").value = s.smtp_user || "";
    $("inputSmtpHost").value = s.smtp_host || "smtp.gmail.com";
    $("inputSmtpPort").value = s.smtp_port || 587;
  } catch (err) {
    console.error("Settings laden fehlgeschlagen:", err);
  }
}

function showSettingsFeedback(message, isOk) {
  const el = $("settingsFeedback");
  el.textContent = message;
  el.className = `feedback-msg ${isOk ? "ok" : "err"}`;
  el.classList.remove("hidden");
}

async function saveSettings(event) {
  event.preventDefault();
  const payload = {
    gemini_api_key: $("inputGeminiKey").value || null,
    gemini_model: $("inputGeminiModel").value,
    moodle_course_filter: $("inputCourseFilter").value,
    lookback_hours: parseInt($("inputLookback").value, 10) || 48,
    email_to: $("inputEmailTo").value,
    smtp_user: $("inputSmtpUser").value,
    smtp_app_password: $("inputSmtpPass").value || null,
    smtp_host: $("inputSmtpHost").value,
    smtp_port: parseInt($("inputSmtpPort").value, 10) || 587,
  };
  try {
    const res = await apiFetch("/api/settings", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    showSettingsFeedback(`✅ ${res.message}`, true);
    await loadSettingsForm();
    await loadDashboard();
  } catch (err) {
    showSettingsFeedback(`❌ ${err.message}`, false);
  }
}

async function sendTestEmail() {
  const btn = $("btnTestEmail");
  btn.disabled = true;
  showSettingsFeedback("⏳ Sende Test-E-Mail…", true);
  try {
    const res = await apiFetch("/api/actions/test-email", { method: "POST" });
    showSettingsFeedback(`✅ ${res.message}`, true);
  } catch (err) {
    showSettingsFeedback(`❌ ${err.message}`, false);
  } finally {
    btn.disabled = false;
  }
}

async function loadLogs() {
  try {
    const data = await apiFetch("/api/logs?lines=150");
    $("logsPre").textContent = data.lines.length
      ? data.lines.join("\n")
      : "Noch keine Log-Einträge vorhanden.";
    $("logsPre").scrollTop = $("logsPre").scrollHeight;
  } catch (err) {
    $("logsPre").textContent = `Fehler beim Laden: ${err.message}`;
  }
}

function bindEvents() {
  document.querySelectorAll(".tab, .mobile-nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  document.querySelectorAll("[data-goto-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.gotoTab));
  });

  $("cloudUnlockForm").addEventListener("submit", handleCloudUnlock);
  $("btnCloudLock").addEventListener("click", lockCloudApp);
  if ($("btnCloudRefresh")) $("btnCloudRefresh").addEventListener("click", handleCloudRefreshClick);
  if ($("btnCloudRefreshOptions")) $("btnCloudRefreshOptions").addEventListener("click", openCloudRefreshModal);
  if ($("btnCloseCloudRefreshModal")) $("btnCloseCloudRefreshModal").addEventListener("click", closeCloudRefreshModal);
  if ($("cloudRefreshModal")) {
    $("cloudRefreshModal").addEventListener("click", (e) => {
      if (e.target === $("cloudRefreshModal")) closeCloudRefreshModal();
    });
  }
  if ($("cloudTokenForm")) $("cloudTokenForm").addEventListener("submit", submitCloudToken);
  if ($("btnCloudTriggerFast")) $("btnCloudTriggerFast").addEventListener("click", () => triggerCloudWorkflow(false));
  if ($("btnCloudTriggerForce")) $("btnCloudTriggerForce").addEventListener("click", () => triggerCloudWorkflow(true));
  if ($("btnCloudClearToken")) $("btnCloudClearToken").addEventListener("click", clearCloudToken);
  if ($("btnCloudReloadSaved")) {
    $("btnCloudReloadSaved").addEventListener("click", () => {
      closeCloudRefreshModal();
      reloadCloudDataNow(true);
    });
  }
  if ($("btnCloudReloadSetup")) {
    $("btnCloudReloadSetup").addEventListener("click", () => {
      closeCloudRefreshModal();
      reloadCloudDataNow(true);
    });
  }

  $("btnLogin").addEventListener("click", openLoginModal);
  $("btnSetupLogin").addEventListener("click", openLoginModal);
  $("btnCloseLoginModal").addEventListener("click", closeLoginModal);
  $("loginModal").addEventListener("click", (e) => {
    if (e.target === $("loginModal")) closeLoginModal();
  });
  $("loginCredentialsForm").addEventListener("submit", submitCredentialLogin);
  $("btnBrowserLogin").addEventListener("click", triggerBrowserLogin);
  $("btnScan").addEventListener("click", () => triggerScan(false));
  $("btnScanEmail").addEventListener("click", () => triggerScan(true));

  $("briefingHistorySelect").addEventListener("change", async (e) => {
    const id = e.target.value;
    if (!id) return;
    if (IS_CLOUD_MODE) {
      const cached = state.dashboard?.briefings_by_id?.[String(id)];
      if (cached) renderBriefing(cached);
      return;
    }
    try {
      const briefing = await apiFetch(`/api/briefings/${id}`);
      renderBriefing(briefing);
    } catch (err) {
      console.error("Briefing laden fehlgeschlagen:", err);
    }
  });

  $("taskSearch").addEventListener("input", applyTaskFilters);
  $("taskCourseFilter").addEventListener("change", applyTaskFilters);
  document.querySelectorAll("#taskStatusChips .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.querySelectorAll("#taskStatusChips .chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      state.taskStatusFilter = chip.dataset.status;
      applyTaskFilters();
    });
  });

  document.querySelectorAll("#eventViewSwitch .view-switch-btn").forEach((btn) => {
    btn.addEventListener("click", () => setEventViewMode(btn.dataset.view));
  });
  $("eventSearch").addEventListener("input", applyEventFilters);
  $("eventCourseFilter").addEventListener("change", applyEventFilters);
  document.querySelectorAll("#eventFilterChips .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.querySelectorAll("#eventFilterChips .chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      state.eventFilter = chip.dataset.filter;
      applyEventFilters();
    });
  });
  if ($("btnScanEvents")) $("btnScanEvents").addEventListener("click", () => triggerDeepEventScan(false));
  if ($("btnForceEvents")) $("btnForceEvents").addEventListener("click", () => triggerDeepEventScan(true));
  if ($("btnPhOnlineLogin")) $("btnPhOnlineLogin").addEventListener("click", openPhOnlineModal);
  if ($("btnPhOnlineSync")) $("btnPhOnlineSync").addEventListener("click", triggerPhOnlineSync);
  if ($("btnClosePhOnlineModal")) $("btnClosePhOnlineModal").addEventListener("click", closePhOnlineModal);
  if ($("phOnlineModal")) {
    $("phOnlineModal").addEventListener("click", (e) => {
      if (e.target === $("phOnlineModal")) closePhOnlineModal();
    });
  }
  if ($("phOnlineLoginForm")) $("phOnlineLoginForm").addEventListener("submit", submitPhOnlineLogin);

  $("settingsForm").addEventListener("submit", saveSettings);
  $("btnToggleEmail").addEventListener("click", toggleEmailEnabled);
  $("btnTestEmail").addEventListener("click", sendTestEmail);
  $("btnRefreshLogs").addEventListener("click", loadLogs);
}

window.triggerLogin = triggerLogin;
window.switchTab = switchTab;
window.toggleTaskDetails = toggleTaskDetails;
window.loadTaskSummary = loadTaskSummary;
window.shiftCalendarMonth = shiftCalendarMonth;
window.jumpCalendarMonth = jumpCalendarMonth;
window.jumpCalendarToday = jumpCalendarToday;
window.selectCalendarDate = selectCalendarDate;
window.openCloudRefreshModal = openCloudRefreshModal;

document.addEventListener("DOMContentLoaded", () => {
  initTheme();
  bindEvents();
  loadDashboard();
});
