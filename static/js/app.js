document.addEventListener("DOMContentLoaded", () => {
  // Bulk document selection.
  const selectAll = document.getElementById("select-all-documents");
  if (selectAll) {
    const boxes = Array.from(document.querySelectorAll(".document-select"));
    selectAll.addEventListener("change", () => boxes.forEach((box) => { box.checked = selectAll.checked; }));
    boxes.forEach((box) => box.addEventListener("change", () => {
      selectAll.checked = boxes.length > 0 && boxes.every((item) => item.checked);
      selectAll.indeterminate = boxes.some((item) => item.checked) && !selectAll.checked;
    }));
  }

  // Multi-PDF upload: manifest, duplicate-name preflight and guarded submission.
  const input = document.getElementById("id_source_files");
  const dropZone = document.getElementById("file-drop-zone");
  const listWrap = document.getElementById("selected-files");
  const list = document.getElementById("selected-file-list");
  const count = document.getElementById("selected-count");
  const total = document.getElementById("selected-total");
  const form = document.getElementById("upload-form");
  const submit = form?.querySelector('button[type="submit"]');
  const duplicatePanel = document.getElementById("duplicate-warning");
  const duplicateTitle = document.getElementById("duplicate-warning-title");
  const duplicateSummary = document.getElementById("duplicate-warning-summary");
  const duplicateList = document.getElementById("duplicate-warning-list");
  const confirmLabel = document.getElementById("duplicate-confirm-label");
  const confirmCheckbox = document.getElementById("confirm-duplicate-upload");
  const csrfToken = form?.querySelector('input[name="csrfmiddlewaretoken"]')?.value || "";

  let duplicateKeys = new Set();
  let requestSerial = 0;
  let submissionBypass = false;
  const defaultSubmitText = submit?.textContent?.trim() || "رفع الملفات وبدء المعالجة";

  const formatBytes = (bytes) => {
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  };

  const normalizeFilename = (name) => String(name || "")
    .replace(/\\/g, "/")
    .split("/").pop()
    .normalize("NFKC")
    .trim()
    .replace(/\s+/g, " ")
    .toLocaleLowerCase();

  const renderFiles = (files) => {
    if (!listWrap || !list || !input) return;
    list.innerHTML = "";
    const selected = Array.from(files || []);
    const totalBytes = selected.reduce((sum, file) => sum + file.size, 0);
    listWrap.hidden = selected.length === 0;
    if (count) count.textContent = `${selected.length} ملف`;
    if (total) total.textContent = `إجمالي الحجم: ${formatBytes(totalBytes)}`;
    selected.forEach((file) => {
      const item = document.createElement("li");
      const valid = file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
      item.innerHTML = `<span class="manifest-icon">PDF</span><span class="manifest-name"></span><span class="manifest-size"></span><span class="manifest-status"></span>`;
      item.querySelector(".manifest-name").textContent = file.name;
      item.querySelector(".manifest-size").textContent = formatBytes(file.size);
      const status = item.querySelector(".manifest-status");
      if (!valid) {
        status.textContent = "!";
        item.classList.add("manifest-invalid");
      } else if (duplicateKeys.has(normalizeFilename(file.name))) {
        status.textContent = "مكرر";
        item.classList.add("manifest-duplicate");
      } else {
        status.textContent = "✓";
      }
      list.appendChild(item);
    });
  };

  const setSubmitState = (disabled, text) => {
    if (!submit) return;
    submit.disabled = disabled;
    submit.textContent = text || defaultSubmitText;
    submit.classList.toggle("is-loading", disabled);
  };

  const renderDuplicateReport = (report, resetConfirmation = false) => {
    if (!duplicatePanel || !duplicateList || !duplicateSummary) return;
    const duplicates = Array.isArray(report?.duplicates) ? report.duplicates : [];
    duplicateKeys = new Set(duplicates.map((item) => normalizeFilename(item.name)));
    if (resetConfirmation && confirmCheckbox) confirmCheckbox.checked = false;
    duplicateList.innerHTML = "";

    if (!duplicates.length) {
      duplicatePanel.hidden = true;
      duplicatePanel.classList.remove("is-error");
      if (confirmLabel) confirmLabel.hidden = true;
      renderFiles(input?.files || []);
      return;
    }

    if (duplicateTitle) duplicateTitle.textContent = "تنبيه: توجد أسماء ملفات مكررة";
    duplicateSummary.textContent = "عُثر على أسماء سبق حفظها في أرشيفك أو تكررت داخل الدفعة الحالية. لن يبدأ الرفع قبل مراجعتك وتأكيدك.";
    duplicates.forEach((item) => {
      const li = document.createElement("li");
      const name = document.createElement("strong");
      const details = document.createElement("span");
      name.textContent = item.name;
      const reasons = [];
      if (item.previously_uploaded) {
        const previousCount = item.previous_upload_count > 1 ? ` (${item.previous_upload_count} مرات)` : "";
        const previousNames = Array.isArray(item.previous_names) && item.previous_names.length
          ? `؛ الاسم المحفوظ: ${item.previous_names.join("، ")}`
          : "";
        reasons.push(`موجود في الأرشيف من قبل${previousCount}${previousNames}`);
      }
      if (item.selected_count > 1) reasons.push(`مكرر داخل الاختيار الحالي (${item.selected_count} ملفات)`);
      details.textContent = reasons.join(" · ");
      li.append(name, details);
      duplicateList.appendChild(li);
    });
    duplicatePanel.hidden = false;
    duplicatePanel.classList.remove("is-error");
    if (confirmLabel) confirmLabel.hidden = false;
    renderFiles(input?.files || []);
  };

  const showDuplicateCheckError = (message) => {
    if (!duplicatePanel || !duplicateSummary || !duplicateList) return;
    duplicateKeys = new Set();
    duplicateList.innerHTML = "";
    if (duplicateTitle) duplicateTitle.textContent = "تعذر التحقق من أسماء الملفات";
    duplicateSummary.textContent = message || "لم يبدأ الرفع؛ تعذر الاتصال بخدمة فحص الأسماء. أعد المحاولة.";
    duplicatePanel.hidden = false;
    duplicatePanel.classList.add("is-error");
    if (confirmLabel) confirmLabel.hidden = true;
    renderFiles(input?.files || []);
  };

  const checkDuplicateNames = async () => {
    const files = Array.from(input?.files || []);
    const payload = new FormData();
    files.forEach((file) => payload.append("filenames", file.name));
    const response = await fetch(form.dataset.duplicateCheckUrl, {
      method: "POST",
      body: payload,
      credentials: "same-origin",
      headers: { "X-CSRFToken": csrfToken, "X-Requested-With": "XMLHttpRequest" },
    });
    let data;
    try { data = await response.json(); }
    catch (_) { throw new Error("انتهت الجلسة أو تعذر قراءة استجابة فحص الأسماء. حدّث الصفحة ثم أعد المحاولة."); }
    if (!response.ok) throw new Error(data.error || "تعذر فحص أسماء الملفات.");
    return data;
  };

  const runDuplicatePreflight = async (resetConfirmation = false) => {
    const serial = ++requestSerial;
    if (!input?.files?.length) {
      duplicateKeys = new Set();
      if (duplicatePanel) duplicatePanel.hidden = true;
      if (confirmLabel) confirmLabel.hidden = true;
      return;
    }
    try {
      const report = await checkDuplicateNames();
      if (serial === requestSerial) renderDuplicateReport(report, resetConfirmation);
    } catch (error) {
      if (serial === requestSerial) showDuplicateCheckError(error.message);
    }
  };

  if (input) {
    input.addEventListener("change", () => {
      renderFiles(input.files);
      runDuplicatePreflight(true);
    });
    ["dragenter", "dragover"].forEach((eventName) => dropZone?.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropZone.classList.add("drag-active");
    }));
    ["dragleave", "drop"].forEach((eventName) => dropZone?.addEventListener(eventName, (event) => {
      event.preventDefault();
      dropZone.classList.remove("drag-active");
    }));
    dropZone?.addEventListener("drop", (event) => {
      const transfer = new DataTransfer();
      Array.from(event.dataTransfer.files).forEach((file) => transfer.items.add(file));
      input.files = transfer.files;
      renderFiles(input.files);
      runDuplicatePreflight(true);
    });
  }

  // A fresh server-side check is performed immediately before the file bytes
  // are sent. The upload view repeats the check, so bypassing JavaScript cannot
  // silently create an unacknowledged duplicate.
  form?.addEventListener("submit", async (event) => {
    if (submissionBypass) return;
    event.preventDefault();
    const files = Array.from(input?.files || []);
    if (!files.length) return;

    requestSerial += 1; // Invalidate any older, slower check from the selection event.
    setSubmitState(true, "جارٍ فحص أسماء الملفات…");
    try {
      const report = await checkDuplicateNames();
      renderDuplicateReport(report, false);
      const duplicates = Array.isArray(report.duplicates) ? report.duplicates : [];
      if (duplicates.length && !confirmCheckbox?.checked) {
        setSubmitState(false);
        duplicatePanel?.scrollIntoView({ behavior: "smooth", block: "center" });
        confirmCheckbox?.focus();
        window.alert("تم العثور على اسم ملف موجود من قبل. راجع التنبيه وحدد مربع تأكيد المتابعة قبل الرفع.");
        return;
      }
      submissionBypass = true;
      setSubmitState(true, "جارٍ إرسال الملفات بأمان…");
      HTMLFormElement.prototype.submit.call(form);
    } catch (error) {
      setSubmitState(false);
      showDuplicateCheckError(error.message);
    }
  });

  const serverDuplicateData = document.getElementById("server-duplicate-data");
  if (serverDuplicateData) {
    try {
      renderDuplicateReport({ duplicates: JSON.parse(serverDuplicateData.textContent) }, true);
      if (duplicateSummary) duplicateSummary.textContent = "تم اكتشاف الأسماء أثناء التحقق النهائي. أعد تحديد الملفات، ثم أكد المتابعة عند الرغبة في رفعها.";
    } catch (_) {
      showDuplicateCheckError("تعذر عرض تقرير الأسماء المكررة. حدّث الصفحة ثم أعد المحاولة.");
    }
  }

  // Poll the detail page while the worker is active. No polling on other screens.
  const livePanel = document.querySelector("[data-auto-refresh='1']");
  if (livePanel) {
    window.setTimeout(() => window.location.reload(), 5000);
  }
});


// Bootstrap progressive enhancements: tooltips and mobile sidebar navigation.
document.addEventListener("DOMContentLoaded", () => {
  if (!window.bootstrap) return;
  document.documentElement.classList.add("bootstrap-ready");
  document.querySelectorAll('[data-bs-toggle="tooltip"]').forEach((element) => {
    window.bootstrap.Tooltip.getOrCreateInstance(element);
  });
  const sidebar = document.getElementById("smartArchiveSidebar");
  if (sidebar) {
    sidebar.querySelectorAll(".main-nav a").forEach((link) => {
      link.addEventListener("click", () => {
        if (window.matchMedia("(max-width: 991.98px)").matches) {
          window.bootstrap.Offcanvas.getOrCreateInstance(sidebar).hide();
        }
      });
    });
  }
});


// Toggle the barcode input when the entire PDF is explicitly one document.
document.addEventListener("DOMContentLoaded", () => {
  const toggleField = (selector, fieldSelector) => {
    const field = document.querySelector(fieldSelector);
    const choices = Array.from(document.querySelectorAll(selector));
    if (!field || !choices.length) return;
    const sync = () => {
      const selected = choices.find((choice) => choice.checked)?.value || "barcode";
      const showBarcode = selected === "barcode";
      field.hidden = !showBarcode;
      const input = field.querySelector("input[name='separator_barcode']");
      if (input) input.disabled = !showBarcode;
    };
    choices.forEach((choice) => choice.addEventListener("change", sync));
    sync();
  };
  toggleField("input[name='separator_mode']", ".separator-barcode-field");
  const retrySelect = document.getElementById("retry-separator-mode");
  const retryField = document.querySelector(".retry-barcode-field");
  if (retrySelect && retryField) {
    const syncRetry = () => {
      retryField.hidden = retrySelect.value !== "barcode";
      const input = retryField.querySelector("input[name='separator_barcode']");
      if (input) input.disabled = retryField.hidden;
    };
    retrySelect.addEventListener("change", syncRetry);
    syncRetry();
  }
});
