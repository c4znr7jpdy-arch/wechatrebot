"use strict";

const issueForm = document.querySelector('input[name="action"][value="issue"]')?.form;
if (issueForm) {
  const plan = issueForm.elements.namedItem("plan");
  const credits = issueForm.elements.namedItem("rebind_credits");
  const quantity = issueForm.elements.namedItem("quantity");
  const validDays = issueForm.elements.namedItem("valid_days");
  const submitButton = issueForm.querySelector('button[type="submit"]');
  const updateFields = () => {
    const topup = issueForm.elements.namedItem("mode").value === "rebind_credit";
    document.getElementById("duration-fields").hidden = topup;
    document.getElementById("credit-fields").hidden = !topup;
    plan.disabled = topup;
    credits.disabled = !topup;
  };
  const updateSubmitLabel = () => {
    if (!quantity || !submitButton) return;
    const count = Number.parseInt(quantity.value, 10);
    submitButton.textContent = Number.isInteger(count) && count > 1 ? `批量生成 ${count} 个激活码` : "生成激活码";
  };
  issueForm.querySelectorAll('input[name="mode"]').forEach(control => control.addEventListener("change", updateFields));
  issueForm.querySelectorAll("[data-credits]").forEach(button => button.addEventListener("click", () => {
    credits.value = button.dataset.credits;
  }));
  issueForm.querySelectorAll("[data-quantity]").forEach(button => button.addEventListener("click", () => {
    if (!quantity) return;
    quantity.value = button.dataset.quantity;
    updateSubmitLabel();
  }));
  issueForm.querySelectorAll("[data-valid-days]").forEach(button => button.addEventListener("click", () => {
    if (!validDays) return;
    validDays.value = button.dataset.validDays;
  }));
  quantity?.addEventListener("input", updateSubmitLabel);
  quantity?.addEventListener("change", updateSubmitLabel);
  updateFields();
  updateSubmitLabel();
}

document.querySelectorAll('form[method="post"]').forEach(form => form.addEventListener("submit", () => {
  form.querySelectorAll('button[type="submit"]').forEach(button => { button.disabled = true; });
}));

const codeInput = document.getElementById("activation-code");
const copyButton = document.getElementById("copy-code");
const batchCodes = document.getElementById("batch-codes");
const copyBatchButton = document.getElementById("copy-batch-codes");
const copyStatus = document.getElementById("copy-status");

document.querySelector('input[name="device"]')?.addEventListener("paste", event => {
  const text = event.clipboardData?.getData("text/plain")?.trim() || "";
  const details = /^新设备编号 ([a-f0-9]{64})(?:\r?\n本机现有授权 [a-f0-9]{32})?$/.exec(text);
  if (details) {
    event.preventDefault();
    event.currentTarget.value = details[1];
  }
});

if (codeInput && copyButton && copyStatus) {
  codeInput.addEventListener("click", () => codeInput.select());
  copyButton.addEventListener("click", async () => {
    codeInput.select();
    try {
      await navigator.clipboard.writeText(codeInput.value);
      copyStatus.textContent = "已复制";
    } catch {
      copyStatus.textContent = "已选中激活码，请按 Ctrl+C 或长按复制";
    }
  });
}

if (batchCodes && copyBatchButton && copyStatus) {
  batchCodes.addEventListener("click", () => batchCodes.select());
  copyBatchButton.addEventListener("click", async () => {
    batchCodes.select();
    try {
      await navigator.clipboard.writeText(batchCodes.value);
      copyStatus.textContent = "已复制全部激活码";
    } catch {
      copyStatus.textContent = "已选中全部激活码，请按 Ctrl+C 复制";
    }
  });
}
