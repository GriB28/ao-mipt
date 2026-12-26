(function () {
  "use strict";

  function getOrCreateWarningBox(input) {
    var container = input.parentNode;
    var existing = container.querySelector(".scan-path-length-warning");
    if (existing) {
      return existing;
    }
    var box = document.createElement("div");
    box.className = "scan-path-length-warning";
    box.style.marginTop = "4px";
    box.style.padding = "6px 10px";
    box.style.borderRadius = "4px";
    box.style.border = "1px solid #d97706";
    box.style.background = "#fffbeb";
    box.style.color = "#92400e";
    box.style.fontSize = "12px";
    box.style.lineHeight = "1.4";
    box.style.display = "none";
    container.appendChild(box);
    return box;
  }

  function showWarning(input, message) {
    var box = getOrCreateWarningBox(input);
    if (message) {
      box.textContent = message;
      box.style.display = "block";
    } else {
      box.textContent = "";
      box.style.display = "none";
    }
  }

  function predictLength(overhead, seasonSlug, stageSlug) {
    return overhead + (seasonSlug || "").length + (stageSlug || "").length;
  }

  function checkStageAdmin() {
    var slugInput = document.querySelector('input[data-scan-role="stage"]');
    if (!slugInput) {
      return;
    }
    var limit = parseInt(slugInput.dataset.scanPathLimit, 10);
    var overhead = parseInt(slugInput.dataset.scanPathOverhead, 10);
    var seasonSelect = document.getElementById("id_season");
    var seasonSlugs = {};
    try {
      seasonSlugs = JSON.parse(slugInput.dataset.seasonSlugs || "{}");
    } catch (e) {
      seasonSlugs = {};
    }

    function update() {
      var seasonId = seasonSelect ? seasonSelect.value : "";
      var seasonSlug = seasonSlugs[seasonId] || "";
      var stageSlug = (slugInput.value || "").trim();
      var predicted = predictLength(overhead, seasonSlug, stageSlug);
      if (predicted > limit) {
        var maxSum = limit - overhead;
        showWarning(
          slugInput,
          "Внимание: расчётная длина пути скана (" + predicted + " симв.) превышает лимит " +
          limit + " симв. (сумма slug сезона и этапа не должна превышать " + maxSum + " симв.)."
        );
      } else {
        showWarning(slugInput, "");
      }
    }

    slugInput.addEventListener("input", update);
    if (seasonSelect) {
      seasonSelect.addEventListener("change", update);
    }
    update();
  }

  function checkSeasonAdmin() {
    var seasonInput = document.querySelector('input[data-scan-role="season"]');
    if (!seasonInput) {
      return;
    }
    var limit = parseInt(seasonInput.dataset.scanPathLimit, 10);
    var overhead = parseInt(seasonInput.dataset.scanPathOverhead, 10);
    var maxSum = limit - overhead;
    var defaultStageSlug = seasonInput.dataset.defaultStageSlug || "ochny";

    function getStageInputs() {
      return Array.prototype.slice.call(
        document.querySelectorAll('input[data-scan-role="stage-inline"]')
      ).filter(function (el) {
        // Пропускаем шаблон пустой строки inline-формсета (__prefix__).
        return el.name.indexOf("__prefix__") === -1;
      });
    }

    function update() {
      var seasonSlug = (seasonInput.value || "").trim();
      var stageInputs = getStageInputs();
      var hasAnyOverflow = false;
      var maxPredicted = 0;

      if (stageInputs.length === 0) {
        var fallbackPredicted = predictLength(overhead, seasonSlug, defaultStageSlug);
        if (fallbackPredicted > limit) {
          showWarning(
            seasonInput,
            "Внимание: при slug этапа «" + defaultStageSlug + "» расчётная длина пути скана (" +
            fallbackPredicted + " симв.) превысит лимит " + limit + " симв. (макс. сумма slug: " +
            maxSum + " симв.)."
          );
        } else {
          showWarning(seasonInput, "");
        }
        return;
      }

      stageInputs.forEach(function (stageInput) {
        var stageSlug = (stageInput.value || "").trim();
        var predicted = predictLength(overhead, seasonSlug, stageSlug);
        if (predicted > limit) {
          hasAnyOverflow = true;
          if (predicted > maxPredicted) {
            maxPredicted = predicted;
          }
          showWarning(
            stageInput,
            "Расчётная длина пути скана: " + predicted + " / " + limit +
            " симв. (превышает лимит)."
          );
        } else {
          showWarning(stageInput, "");
        }
      });

      if (hasAnyOverflow) {
        showWarning(
          seasonInput,
          "Внимание: для одного или нескольких этапов расчётная длина пути скана (до " +
          maxPredicted + " симв.) превышает лимит " + limit +
          " симв. (макс. сумма slug сезона и этапа: " + maxSum + " симв.)."
        );
      } else {
        showWarning(seasonInput, "");
      }
    }

    document.addEventListener("input", function (event) {
      var target = event.target;
      if (
        target === seasonInput ||
        (target && target.matches && target.matches('input[data-scan-role="stage-inline"]'))
      ) {
        update();
      }
    });

    // Поддержка добавления новых строк в StageInline.
    document.addEventListener("formset:added", update);
    // Пересчёт после автозаполнения slug из названия (prepopulated_fields).
    var titleInput = document.getElementById("id_title");
    if (titleInput) {
      titleInput.addEventListener("input", function () {
        window.setTimeout(update, 0);
      });
    }
    update();
  }

  function init() {
    checkStageAdmin();
    checkSeasonAdmin();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
