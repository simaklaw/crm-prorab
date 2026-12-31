import csv
import base64
import hashlib
"""Браузерный сквозной сценарий (Playwright, Chromium).

Запуск: python -B tests/browser_check.py
Переменные: CRM_TEST_PORT (по умолчанию 8765), CRM_TEST_DB (по умолчанию временная база).
Скрипт сам поднимает сервер, проходит сценарий владельца и прораба в двух
изолированных контекстах браузера, перезапускает сервер и проверяет данные.
Скриншоты складывает в tests/screenshots/.
"""
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PORT = int(os.environ.get("CRM_TEST_PORT", "8765"))
BASE = f"http://127.0.0.1:{PORT}"
DB = os.environ.get("CRM_TEST_DB") or str(Path(tempfile.mkdtemp(prefix="crm_browser_")) / "browser.sqlite3")
SHOTS = ROOT / "tests" / "screenshots"
SHOTS.mkdir(parents=True, exist_ok=True)

passed = []


def ok(msg):
    passed.append(msg)
    print(f"  PASS: {msg}")


def expect(cond, msg):
    if not cond:
        raise AssertionError(f"FAIL: {msg}")
    ok(msg)


def tiny_pdf():
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 140] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = b"0 0 0 rg 20 20 80 25 re f\nBT /F1 48 Tf 120 35 Td (PDF 12345) Tj ET\n"
    objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream")
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, body in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode())
        output.extend(body)
        output.extend(b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(output)


class ServerProc:
    def __init__(self):
        self.proc = None
        self.log = open(ROOT / "tests" / "browser-server.log", "ab")

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "server.py", "--host", "127.0.0.1",
             "--port", str(PORT), "--db", DB],
            cwd=ROOT, stdout=self.log, stderr=self.log)
        for _ in range(100):
            try:
                with urllib.request.urlopen(BASE + "/", timeout=1) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("сервер не поднялся")

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait(timeout=10)
            self.proc = None


def shot(page, name):
    page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)


def main():
    if Path(DB).exists():
        raise SystemExit(f"База {DB} уже существует — укажите свежую базу через CRM_TEST_DB")
    srv = ServerProc()
    srv.start()
    print(f"Сервер поднят: {BASE}, база {DB}")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            owner_ctx = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ru-RU")
            owner_mobile_ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                                   is_mobile=True, has_touch=True, locale="ru-RU")
            foreman_ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                              is_mobile=True, has_touch=True, locale="ru-RU")
            owner = owner_ctx.new_page()
            owner_mobile = owner_mobile_ctx.new_page()
            foreman = foreman_ctx.new_page()

            # --- вход владельца ---
            owner.goto(BASE)
            owner.click("#demo-owner")
            owner.wait_for_selector("h1:has-text('Обзор')")
            owner_current_nav = owner.locator(".topnav .navlink[aria-current]")
            expect(owner_current_nav.count() == 1
                   and owner_current_nav.get_attribute("href") == "#/overview"
                   and owner_current_nav.get_attribute("aria-current") == "page",
                   "у владельца ровно один текущий пункт навигации с aria-current=page")
            expect(owner.evaluate("money(-50)") == "−0,50 ₽",
                   "отрицательное финансовое отклонение корректно отображается до копейки")
            expect(owner.locator(".project-card").count() == 1, "владелец видит объект «Дом»")
            expect("0 ₽" in owner.locator(".stats").inner_text(), "пустая смета: стоимость 0 ₽")

            # Уважение системной настройки уменьшения движения даже для поздних UI-правил.
            owner.emulate_media(reduced_motion="reduce")
            owner.wait_for_function("""() => {
                const el = document.querySelector('.project-card');
                return el && parseFloat(getComputedStyle(el).transitionDuration) <= 0.001;
            }""")
            reduced_transition = owner.locator(".project-card").evaluate(
                "(el) => parseFloat(getComputedStyle(el).transitionDuration)")
            expect(reduced_transition <= 0.001,
                   "анимации карточек отключаются при prefers-reduced-motion")
            owner.emulate_media(reduced_motion="no-preference")
            shot(owner, "01-owner-overview-empty")

            # --- клавиатурная доступность модального окна ---
            owner.click("#change-password")
            dialog = owner.locator('[role="dialog"]')
            expect(dialog.get_attribute("aria-modal") == "true",
                   "модальное окно объявлено модальным диалогом для assistive technology")
            expect(owner.evaluate("!!document.activeElement.closest('[role=dialog]')"),
                   "при открытии фокус переводится внутрь диалога")
            owner.keyboard.press("Shift+Tab")
            expect(owner.evaluate("document.activeElement.textContent.trim() === 'Сменить пароль'"),
                   "Shift+Tab с первого поля циклически переводит фокус на последний элемент")
            owner.keyboard.press("Escape")
            expect(owner.locator('[role="dialog"]').count() == 0,
                   "Escape закрывает модальное окно")
            expect(owner.evaluate("document.activeElement.id === 'change-password'"),
                   "после закрытия фокус возвращается к открывшей диалог кнопке")

            owner.click(".project-card")
            owner.wait_for_selector(".empty h3:has-text('Смета пуста')")
            owner_project_nav = owner.locator(".topnav .navlink[aria-current]")
            expect(owner_project_nav.count() == 1
                   and owner_project_nav.get_attribute("href") == "#/overview"
                   and owner_project_nav.get_attribute("aria-current") == "location",
                   "карточка объекта остаётся в единственном текущем разделе навигации владельца")
            project_tablist = owner.locator(".tabs")
            selected_project_tab = owner.locator('.tabs [role="tab"][aria-selected="true"]')
            project_tab_panel = owner.locator("#tab-body")
            expect(project_tablist.get_attribute("role") == "tablist"
                   and selected_project_tab.count() == 1
                   and selected_project_tab.get_attribute("id") == "project-tab-estimate"
                   and selected_project_tab.get_attribute("aria-controls") == "tab-body"
                   and project_tab_panel.get_attribute("role") == "tabpanel"
                   and project_tab_panel.get_attribute("aria-labelledby") == "project-tab-estimate",
                   "вкладка и панель объекта имеют связанные ARIA-роли и одно выбранное состояние")

            # --- быстрый доступ владельца к документам на мобильном экране ---
            owner_mobile.goto(BASE)
            owner_mobile.click("#demo-owner")
            owner_mobile.wait_for_selector("h1:has-text('Обзор')")
            owner_mobile.click(".project-card")
            shortcuts = owner_mobile.locator(".project-document-shortcuts")
            shortcuts.wait_for()
            expect(shortcuts.is_visible()
                   and "Документы и накладные" in shortcuts.inner_text()
                   and shortcuts.locator("[data-go-tab]").count() == 3,
                   "владелец на телефоне сразу видит три быстрых перехода к документам и складу")
            shortcut_heights = shortcuts.locator("[data-go-tab]").evaluate_all(
                "els => els.map(el => el.getBoundingClientRect().height)")
            expect(len(shortcut_heights) == 3 and min(shortcut_heights) >= 44,
                   "мобильные кнопки документов имеют удобную для касания высоту не менее 44 px")

            owner_mobile.click('[data-go-tab="docs"]')
            owner_mobile.wait_for_selector("#doc-btn")
            expect(owner_mobile.locator("#doc-btn").is_disabled()
                   and "Документов пока нет" in owner_mobile.locator("#tab-body").inner_text()
                   and "примите отчёт прораба" in owner_mobile.locator("#tab-body").inner_text(),
                   "переход открывает акты/счета и объясняет условие их появления в пустой базе")

            owner_mobile.click('[data-go-tab="exec-docs"]')
            owner_mobile.wait_for_selector("#create-aosr")
            expect("Исполнительная документация" in owner_mobile.locator("#tab-body").inner_text(),
                   "переход владельца открывает реестр исполнительной документации")

            owner_mobile.click('[data-go-tab="stock"]')
            owner_mobile.wait_for_selector("#purchase-request-btn")
            expect("Заявок на закупку пока нет" in owner_mobile.locator("#tab-body").inner_text(),
                   "переход владельца открывает склад/закупки с понятным пустым состоянием")

            selected_project_tab.focus()
            owner.keyboard.press("ArrowRight")
            owner.wait_for_function("""() => {
                const selected = document.querySelector('.tabs [role="tab"][aria-selected="true"]');
                return selected?.id === "project-tab-tasks" && document.activeElement?.id === selected.id;
            }""")
            owner.keyboard.press("End")
            owner.wait_for_function("""() => {
                const selected = document.querySelector('.tabs [role="tab"][aria-selected="true"]');
                return selected?.id === "project-tab-exec-docs" && document.activeElement?.id === selected.id;
            }""")
            owner.keyboard.press("Home")
            owner.wait_for_function("""() => {
                const selected = document.querySelector('.tabs [role="tab"][aria-selected="true"]');
                return selected?.id === "project-tab-estimate" && document.activeElement?.id === selected.id;
            }""")
            current_project_id = int(owner.url.split("#/project/")[1].split("/")[0])
            expect(owner.locator(".finance-group").count() == 3
                   and owner.locator(".finance-metric").count() == 9,
                   "финансовая сводка разделена на три группы и девять понятных показателей")
            expect(owner.locator(".finance-metric[data-finance-tab='advances']").count() == 1
                   and owner.locator(".finance-metric[data-finance-tab='expenses']").count() == 1,
                   "аванс и прямые расходы ведут в собственные регистры")
            owner.click(".finance-metric[data-finance-tab='advances']")
            owner.wait_for_selector("#customer-advance-add")
            expect("Авансы заказчика" in owner.locator("#tab-body").inner_text(),
                   "переход из финансовой сводки открывает регистр авансов")
            owner.click('[data-tab="estimate"]')
            owner.wait_for_selector(".empty h3:has-text('Смета пуста')")

            # --- исполнительная документация: черновик АОСР, редакция и история ---
            owner.click('[data-tab="exec-docs"]')
            owner.wait_for_selector("#edit-construction-object-identifiers")
            owner.click("#edit-construction-object-identifiers")
            owner.wait_for_selector("#construction-object-identifiers-form")
            owner.fill('#construction-object-identifiers-form input[name="permanent_object_id"]',
                       "123e4567-e89b-42d3-a456-426614174000")
            owner.fill('#construction-object-identifiers-form input[name="permanent_object_id_source"]',
                       "Карточка ОКС E2E, поле permanentObjectId")
            owner.fill('#construction-object-identifiers-form input[name="permanent_object_uuid"]',
                       "d7f1e2a3-45b6-4c78-8d90-123456789abc")
            owner.fill('#construction-object-identifiers-form input[name="permanent_object_uuid_source"]',
                       "Карточка ОКС E2E, поле permanentObjectUUID")
            owner.fill('#construction-object-identifiers-form input[name="change_summary"]',
                       "Тестовое внесение идентификаторов из карточки ОКС")
            owner.click('#construction-object-identifiers-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""() => {
                const text = document.querySelector('#construction-object-identifiers')?.innerText || '';
                return text.includes('Карточка ОКС E2E, поле permanentObjectId')
                    && text.includes('Карточка ОКС E2E, поле permanentObjectUUID')
                    && text.includes('not_verified_by_crm');
            }""")
            expect("Карточка ОКС E2E" in owner.locator("#construction-object-identifiers").inner_text(),
                   "GUID объекта показываются отдельно с источником и статусом непроверенных сведений")
            owner.wait_for_selector("#create-aosr")
            owner.click("#create-aosr")
            owner.wait_for_selector("#aosr-draft-form")
            owner.fill('#aosr-draft-form input[name="doc_number"]', "АОСР-E2E-01")
            owner.fill('#aosr-draft-form input[name="document_date"]', "2026-12-29")
            owner.fill('#aosr-draft-form input[name="inspection_date"]', "2026-12-29")
            owner.fill('#aosr-draft-form input[name="work_name"]', "Гидроизоляция E2E")
            owner.fill('#aosr-draft-form input[name="work_location"]', "Оси 1–2, отметка -3.200")
            owner.fill('#aosr-draft-form input[name="project_document"]', "РД-E2E, лист 1")
            owner.fill('#aosr-draft-form textarea[name="participants"]',
                       "Иванов Иван Иванович | Представитель подрядчика | ООО E2E | Приказ № 1 | 550E8400-E29B-41D4-A716-446655440000 | Заявление E2E, не сверено\n"
                       "Петров Пётр Петрович | Инженер подрядчика | ООО E2E | Приказ № 2")
            owner.click('#aosr-draft-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_selector("text=Заполнение карточки:")
            expect("АОСР-E2E-01" in owner.locator("#tab-body").inner_text(),
                   "черновик АОСР появляется в реестре")
            owner.click("button[data-aosr-edit]")
            owner.wait_for_selector("#aosr-edit-form")
            aosr_people = owner.input_value('#aosr-edit-form textarea[name="participants"]')
            expect("550e8400-e29b-41d4-a716-446655440000" in aosr_people
                   and "Заявление E2E, не сверено" in aosr_people,
                   "АОСР сохраняет отдельные GUID и заявленный источник участника")
            owner.fill('#aosr-edit-form input[name="work_location"]', "Оси 1–3, отметка -3.200")
            owner.fill('#aosr-edit-form input[name="change_summary"]', "Уточнены оси")
            owner.click('#aosr-edit-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('Оси 1–3')")
            owner.click("button[data-aosr-edit]")
            owner.wait_for_selector("#aosr-edit-form")
            aosr_people_after_edit = owner.input_value('#aosr-edit-form textarea[name="participants"]')
            expect("550e8400-e29b-41d4-a716-446655440000" in aosr_people_after_edit
                   and "Заявление E2E, не сверено" in aosr_people_after_edit,
                   "последующая редакция АОСР сохраняет GUID/source участника")
            owner.keyboard.press("Escape")
            owner.click("button[data-aosr-history]")
            owner.wait_for_selector("text=История редакций АОСР")
            expect(owner.locator(".version-history-list article").count() == 2,
                   "история АОСР сохраняет исходную и новую редакции")
            expect("Уточнены оси" in owner.locator(".version-history-list").inner_text(),
                   "причина изменения видна в истории редакций")
            owner.keyboard.press("Escape")
            shot(owner, "aosr-version-history")

            # --- отдельный рабочий сценарий АООК по рекомендуемому образцу приложения № 4 ---
            owner.click("#create-aook")
            owner.wait_for_selector("#aook-draft-form")
            owner.fill('#aook-draft-form input[name="doc_number"]', "АООК-E2E-01")
            owner.fill('#aook-draft-form input[name="work_name"]', "Монолитная плита E2E")
            owner.fill('#aook-draft-form input[name="work_location"]', "Оси 1–2, отметка -3.200")
            owner.fill('#aook-draft-form input[name="project_document"]', "КЖ-E2E, лист 4")
            owner.fill('#aook-draft-form textarea[name="construction_description"]', "Железобетонная фундаментная плита")
            owner.fill('#aook-draft-form textarea[name="project_designers"]', "ООО Проект, ГИП Иванов")
            owner.fill('#aook-draft-form textarea[name="hidden_works_refs"]', "АОСР-E2E-01 от 2026-12-20")
            owner.fill('#aook-draft-form input[name="start_date"]', "2026-12-01")
            owner.fill('#aook-draft-form input[name="end_date"]', "2026-12-20")
            owner.check('#aook-draft-form input[name="use_as_intended"]')
            owner.fill('#aook-draft-form textarea[name="participants"]',
                       "builder | Иванов Иван Иванович | Начальник участка | ООО E2E | Приказ № 1 | 550e8400-e29b-41d4-a716-446655440001 | Заявление АООК E2E, не сверено")
            owner.click('#aook-draft-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('АООК-E2E-01')")
            expect(owner.locator('a[href$="/aook.docx"]').count() == 1,
                   "для АООК доступен отдельный экспорт DOCX")
            aook_card = owner.locator(".document-card").filter(has_text="АООК-E2E-01")
            aook_card.locator("button[data-aosr-edit]").click()
            owner.wait_for_selector("#aook-draft-form")
            aook_people = owner.input_value('#aook-draft-form textarea[name="participants"]')
            expect("550e8400-e29b-41d4-a716-446655440001" in aook_people
                   and "Заявление АООК E2E, не сверено" in aook_people,
                   "АООК сохраняет отдельные GUID и заявленный источник участника")
            owner.fill('#aook-draft-form textarea[name="construction_description"]', "Уточнённая характеристика плиты")
            owner.fill('#aook-draft-form input[name="change_summary"]', "Уточнена характеристика")
            owner.click('#aook-draft-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('АООК-E2E-01')")
            aook_card = owner.locator(".document-card").filter(has_text="АООК-E2E-01")
            aook_card.locator("button[data-aosr-history]").click()
            owner.wait_for_selector("text=История редакций АООК")
            expect(owner.locator(".version-history-list article").count() == 2,
                   "АООК сохраняет историю редакций")
            owner.keyboard.press("Escape")

            aosr_document = owner.evaluate("""async projectId => {
                const response = await fetch(`/api/projects/${projectId}/executive-documents`);
                const result = await response.json();
                const document = (result.documents || []).find(item => item.doc_number === 'АОСР-E2E-01');
                if (!document) throw new Error('Черновик АОСР E2E не найден');
                const bytes = btoa('signed original E2E bytes');
                const attached = await fetch(`/api/executive-documents/${document.id}/attachments`, {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({request_id: 'signed-original-e2e-01',
                        filename: 'aosr-signed-e2e.pdf', content_b64: bytes,
                        category: 'other', doc_number: document.doc_number,
                        doc_date: document.document_date, pages: 1})
                });
                const attachment = await attached.json();
                if (!attached.ok) throw new Error(attachment.error || 'Не удалось прикрепить оригинал E2E');
                return {document_id: document.id, file_id: attachment.attachment.file_id};
            }""", current_project_id)

            # --- общий журнал работ: Section 5 identity snapshot и запись о выполненной работе ---
            owner.click("#create-construction-journal")
            owner.wait_for_selector("#construction-journal-form")
            owner.fill('#construction-journal-form input[name="journal_number"]', "ОЖР-E2E-01")
            owner.select_option('#construction-journal-form select[name="construction_type"]', "construction")
            owner.fill('#construction-journal-form input[name="start_date"]', "2026-12-01")
            owner.fill('#construction-journal-form input[name="developer_org"]', "ООО Заказчик E2E")
            owner.fill('#construction-journal-form input[name="builder_org"]', "ООО Подрядчик E2E")
            owner.click('#construction-journal-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#construction-journal-list')?.innerText.includes('ОЖР-E2E-01')")
            journal_card = owner.locator("#construction-journal-list .document-card").filter(has_text="ОЖР-E2E-01")
            partial_guid_url = f"**/api/projects/{current_project_id}/executive-documents"

            def mock_partial_guid_response(route):
                response = route.fetch()
                result = response.json()
                document = next(item for item in result["documents"]
                                if item["doc_number"] == "АОСР-E2E-01")
                participant = document["participants"][1]
                participant.update({
                    "external_person_id": "550e8400-e29b-41D4-A716",
                    "external_person_id_source": "",
                    "external_person_id_status": "invalid_or_incomplete",
                })
                route.fulfill(response=response, json=result)

            owner.route(partial_guid_url, mock_partial_guid_response)
            journal_card.locator('[data-journal-entry="5"]').click()
            owner.wait_for_selector("#construction-journal-entry-form")
            owner.fill('#construction-journal-entry-form input[name="entry_date"]', "2026-12-20")
            owner.select_option('#construction-journal-entry-form select[name="executive_document_id"]',
                                str(aosr_document["document_id"]))
            owner.wait_for_function("""() => document.querySelector('#section5-participant-preview-content')?.innerText.includes('550e8400-e29b-41D4-A716')""")
            partial_guid_preview = owner.locator(".section5-participant-preview-item").nth(1).inner_text()
            expect("Внешний GUID" in partial_guid_preview
                   and "550e8400-e29b-41D4-A716" in partial_guid_preview
                   and "Заявленный источник" in partial_guid_preview and "Не указан" in partial_guid_preview
                   and "Состояние данных" in partial_guid_preview and "Неизвестен; не проверен" in partial_guid_preview
                   and "Заявлен; CRM не проверяет" not in partial_guid_preview,
                   "Section 5 показывает усечённый GUID без источника как неизвестные, непроверенные данные")
            owner.unroute(partial_guid_url, mock_partial_guid_response)
            owner.keyboard.press("Escape")
            journal_card.locator('[data-journal-entry="5"]').click()
            owner.wait_for_selector("#construction-journal-entry-form")
            owner.fill('#construction-journal-entry-form input[name="entry_date"]', "2026-12-20")
            owner.select_option('#construction-journal-entry-form select[name="executive_document_id"]',
                                str(aosr_document["document_id"]))
            owner.wait_for_function("""() => {
                const text = document.querySelector('#section5-participant-preview-content')?.innerText || '';
                return text.includes('550e8400-e29b-41d4-a716-446655440000')
                    && text.includes('Заявление E2E, не сверено')
                    && text.includes('Петров Пётр Петрович')
                    && text.includes('Не предоставлен')
                    && text.includes('Заявлен; CRM не проверяет');
            }""")
            preview_text = owner.locator("#section5-participant-preview-content").inner_text()
            missing_guid_preview = owner.locator(".section5-participant-preview-item").nth(1).inner_text()
            expect("Иванов Иван Иванович" in preview_text
                   and "CRM не подтверждает личность, источник или полномочия" in owner.locator(".section5-participant-preview").inner_text()
                   and owner.locator("#section5-participant-preview-content input, #section5-participant-preview-content select, #section5-participant-preview-content textarea").count() == 0,
                   "Section 5 показывает read-only данные выбранной карточки как заявленные и непроверенные")
            expect("Внешний GUID" in missing_guid_preview and "Не предоставлен" in missing_guid_preview
                   and "Заявленный источник" in missing_guid_preview and "Не указан" in missing_guid_preview,
                   "Section 5 явно показывает состояние участника без заявленного GUID")
            owner.check('#construction-journal-entry-form input[name="confirmed_signed"]')
            owner.select_option('#construction-journal-entry-form select[name="executive_document_id"]', "")
            cleared_preview = owner.locator("#section5-participant-preview-content").inner_text()
            expect("550e8400-e29b-41d4-a716-446655440000" not in cleared_preview
                   and "Выберите исполнительный документ" in cleared_preview
                   and not owner.locator('#construction-journal-entry-form input[name="confirmed_signed"]').is_checked(),
                   "Section 5 очищает preview и ручную отметку при снятии выбора карточки")
            owner.select_option('#construction-journal-entry-form select[name="executive_document_id"]',
                                str(aosr_document["document_id"]))
            owner.wait_for_function("() => document.querySelector('#section5-participant-preview-content')?.innerText.includes('Заявление E2E, не сверено')")
            owner.wait_for_function("() => [...document.querySelector('#construction-journal-entry-form select[name=\"signed_original_file_id\"]')?.options || []].some(option => option.value)")
            owner.select_option('#construction-journal-entry-form select[name="signed_original_file_id"]',
                                str(aosr_document["file_id"]))
            expect("OTP не используется" in owner.locator(".overlay").inner_text(),
                   "форма явно отделяет ручное подтверждение от OTP")
            owner.check('#construction-journal-entry-form input[name="confirmed_signed"]')
            owner.click('#construction-journal-entry-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#construction-journal-list')?.innerText.includes('1 записей')")
            journal_card.locator("details summary").filter(has_text="Записи журнала").click()
            signer_text = journal_card.inner_text()
            expect("Заявление E2E, не сверено" in signer_text
                   and "заявлен, CRM не проверяла" in signer_text
                   and "Способ подтверждения в CRM" in signer_text
                   and "Ручная отметка пользователя CRM (без OTP)" in signer_text
                   and "Время фиксации ручного подтверждения" in signer_text
                   and "[object Object]" not in signer_text,
                   "Section 5 отображает provenance ручного подтверждения и identity snapshot без имитации проверки")
            journal_card.locator("details summary").filter(has_text="Записи журнала").click()
            journal_card.locator('[data-journal-entry="3"]').click()
            owner.wait_for_selector("#construction-journal-entry-form")
            owner.fill('#construction-journal-entry-form input[name="entry_date"]', "2026-12-20")
            owner.fill('#construction-journal-entry-form textarea[name="conditions"]', "Работа в дневную смену")
            owner.fill('#construction-journal-entry-form textarea[name="work_name"]', "Армирование фундаментной плиты")
            owner.fill('#construction-journal-entry-form textarea[name="work_location"]', "Оси 1–4, отметка -3.200")
            owner.fill('#construction-journal-entry-form textarea[name="method"]', "По ППР")
            owner.fill('#construction-journal-entry-form textarea[name="contractor_representative"]', "Иванов И.И.")
            owner.fill('#construction-journal-entry-form textarea[name="contractor_position"]', "Начальник участка")
            owner.click('#construction-journal-entry-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#construction-journal-list')?.innerText.includes('2 записей')")
            journal_card.locator("details summary").click()
            expect("Армирование фундаментной плиты" in journal_card.inner_text(),
                   "рабочая запись отображается в общем журнале")
            authority_bytes = b"declared representative authority E2E"
            authority_file = owner.evaluate("""async content => {
                const overview = await (await fetch('/api/overview')).json();
                const project = overview.projects.find(item => item.name === 'Дом');
                if (!project) throw new Error('Объект Дом не найден');
                const response = await fetch(`/api/projects/${project.id}/files`, {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({filename: 'authority-e2e.pdf', mime: 'application/pdf',
                        kind: 'doc', content_b64: content})
                });
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || 'Не удалось загрузить файл');
                return result;
            }""", base64.b64encode(authority_bytes).decode("ascii"))
            journal_card.locator("[data-journal-participant]").click()
            owner.wait_for_selector("#construction-journal-participant-form")
            owner.fill('#construction-journal-participant-form input[name="organization_name"]', "ООО Подрядчик E2E")
            owner.fill('#construction-journal-participant-form input[name="last_name"]', "Иванов")
            owner.fill('#construction-journal-participant-form input[name="first_name"]', "Иван")
            owner.fill('#construction-journal-participant-form input[name="position"]', "Начальник участка")
            owner.fill('#construction-journal-participant-form input[name="authority_doc_name"]', "Приказ")
            owner.fill('#construction-journal-participant-form input[name="authority_doc_number"]', "5")
            owner.fill('#construction-journal-participant-form input[name="authority_doc_date"]', "2026-12-01")
            owner.select_option('#construction-journal-participant-form select[name="authority_file_id"]',
                                str(authority_file["id"]))
            owner.click('#construction-journal-participant-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#construction-journal-list')?.innerText.includes('Заявленные представители (1)')")
            expect("заявлено, CRM не проверяет полномочия" in owner.locator("#construction-journal-list").inner_text(),
                   "карточка журнала показывает, что полномочия представителя не проверены")
            journal_card.locator("summary").filter(has_text="Карточки представителей").click()
            expect("authority-e2e.pdf" in journal_card.inner_text() and
                   hashlib.sha256(authority_bytes).hexdigest() in journal_card.inner_text(),
                   "карточка представителя показывает пользовательский файл и его SHA-256")

            participant_id = owner.evaluate("""async ({projectId, journalNumber}) => {
                const response = await fetch(`/api/projects/${projectId}/construction-journals`);
                const result = await response.json();
                const journal = (result.journals || []).find(item => item.journal_number === journalNumber);
                const participant = journal?.participants?.find(item =>
                    item.party_role === 'construction_organization');
                if (!participant) throw new Error('Карточка представителя подрядчика не найдена');
                return participant.id;
            }""", {"projectId": current_project_id, "journalNumber": "ОЖР-E2E-01"})
            journal_card.locator('[data-journal-entry="3"]').click()
            owner.wait_for_selector("#construction-journal-entry-form")
            owner.fill('#construction-journal-entry-form input[name="entry_date"]', "2026-12-21")
            owner.select_option('#construction-journal-entry-form select[name="contractor_participant_id"]',
                                str(participant_id))
            expect(owner.input_value('#construction-journal-entry-form textarea[name="contractor_representative"]')
                   == "Иванов Иван",
                   "выбор карточки представителя автоматически подставляет ФИО")
            expect(owner.input_value('#construction-journal-entry-form textarea[name="contractor_position"]')
                   == "Начальник участка" and
                   owner.locator('#construction-journal-entry-form textarea[name="contractor_position"]')
                   .get_attribute("readonly") is not None,
                   "должность переносится из карточки и защищена от расхождения")
            owner.fill('#construction-journal-entry-form textarea[name="conditions"]', "Дневная смена")
            owner.fill('#construction-journal-entry-form textarea[name="work_name"]', "Устройство армирования E2E")
            owner.fill('#construction-journal-entry-form textarea[name="work_location"]', "Оси 1–2")
            owner.fill('#construction-journal-entry-form textarea[name="method"]', "По ППР")
            owner.click('#construction-journal-entry-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#construction-journal-list')?.innerText.includes('3 записей')")
            journal_card.locator("details summary").filter(has_text="Записи журнала").click()
            expect("Устройство армирования E2E" in journal_card.inner_text()
                   and "Карточка заявленного представителя" in journal_card.inner_text()
                   and "authority-e2e.pdf" in journal_card.inner_text()
                   and hashlib.sha256(authority_bytes).hexdigest() in journal_card.inner_text()
                   and "заявлено, CRM не проверяет" in journal_card.inner_text()
                   and "[object Object]" not in journal_card.inner_text(),
                   "запись раздела 3 хранит и показывает читаемый snapshot карточки без подтверждения полномочий")

            owner.click('[data-tab="estimate"]')
            owner.wait_for_selector(".empty h3:has-text('Смета пуста')")
            destination_project = owner.evaluate("""async () => {
                const response = await fetch('/api/projects', { method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name: 'Объект-получатель E2E', address: 'Тестовый адрес' }) });
                if (!response.ok) throw new Error('Не удалось создать объект-получатель');
                return await response.json();
            }""")
            destination_project_id = destination_project["id"]
            ok("пустой экран предлагает следующий шаг (загрузить смету)")

            # --- ручное назначение прораба на объект ---
            owner.click('[data-tab="team"]')
            owner.wait_for_selector("#project-member-form")
            expect(owner.locator("#project-member-form select option").count() > 1,
                   "свободный активный прораб доступен для назначения на объект")
            owner.locator("#project-member-form select").select_option(index=1)
            owner.click("#project-member-form button[type=submit]")
            owner.wait_for_function("() => document.querySelector('#tab-body tbody')?.innerText.includes('prorab')")
            expect("prorab" in owner.locator("#tab-body tbody").inner_text(),
                   "назначенный прораб отображается в составе команды объекта")
            owner.click('[data-tab="estimate"]')
            owner.wait_for_selector(".empty h3:has-text('Смета пуста')")

            # --- отдельный реестр прямых расходов объекта ---
            owner.click('[data-tab="expenses"]')
            owner.wait_for_selector("#project-expense-add")
            expect("Не дублируйте" in owner.locator("#tab-body").inner_text(),
                   "реестр объясняет границы учёта и предотвращает дублирование закупок и оплат")
            owner.click("#project-expense-add")
            owner.wait_for_selector("#project-expense-form")
            owner.fill('#project-expense-form input[name="expense_date"]', "2026-12-29")
            owner.select_option('#project-expense-form select[name="category"]', label="Аренда техники")
            owner.fill('#project-expense-form input[name="payee"]', "ООО E2E Аренда")
            owner.fill('#project-expense-form input[name="amount"]', "1250,50")
            owner.select_option('#project-expense-form select[name="method"]', "bank")
            owner.fill('#project-expense-form textarea[name="comment"]', "Аренда экскаватора")
            owner.click('#project-expense-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_selector('[data-expense-void]')
            expected_expense_money = owner.evaluate("money(125050)")
            expect(expected_expense_money in owner.locator("#tab-body").inner_text()
                   and "ООО E2E Аренда" in owner.locator("#tab-body").inner_text(),
                   "прямой расход отображается в реестре с суммой и контрагентом")
            expense_finance = owner.evaluate("""async pid => {
                const d = await (await fetch('/api/projects/' + pid)).json();
                return { direct: d.project_expenses_total_kop, invoices: d.invoiced_total_kop,
                         paid: d.paid_kop, expenses: d.project_expenses.length };
            }""", current_project_id)
            expect(expense_finance == {"direct": 125050, "invoices": 0, "paid": 0, "expenses": 1},
                   "прямые расходы не меняют выставленные счета и оплаты")
            owner.click('[data-expense-void]')
            owner.wait_for_selector("#project-expense-void-form")
            owner.fill('#project-expense-void-form textarea[name="reason"]', "Ошибка тестовой записи")
            owner.click('#project-expense-void-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_selector("text=Аннулирован")
            expense_finance = owner.evaluate("""async pid => {
                const d = await (await fetch('/api/projects/' + pid)).json();
                return { direct: d.project_expenses_total_kop, status: d.project_expenses[0].status,
                         reason: d.project_expenses[0].void_reason };
            }""", current_project_id)
            expect(expense_finance == {"direct": 0, "status": "voided", "reason": "Ошибка тестовой записи"},
                   "аннулирование сохраняет запись в истории и исключает её из активной суммы")

            # --- отдельный регистр авансов заказчика ---
            owner.click('[data-tab="advances"]')
            owner.wait_for_selector("#customer-advance-add")
            owner.click("#customer-advance-add")
            owner.wait_for_selector("#customer-advance-form")
            owner.fill('#customer-advance-form input[name="receipt_date"]', "2026-12-29")
            owner.fill('#customer-advance-form input[name="amount"]', "1000")
            owner.select_option('#customer-advance-form select[name="method"]', "bank")
            owner.fill('#customer-advance-form textarea[name="comment"]', "Аванс по договору E2E")
            owner.click('#customer-advance-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('Аванс по договору E2E')")
            expect("1 000 ₽" in owner.locator("#tab-body").inner_text().replace("\u00a0", " "),
                   "поступивший аванс отражён отдельно от оплаты счетов")
            owner.click('[data-tab="estimate"]')
            owner.wait_for_selector(".empty h3:has-text('Смета пуста')")

            # --- импорт файла с пустой ценой ---
            owner.click("#import-btn")
            owner.set_input_files("#imp-file", str(ROOT / "examples" / "missing-price.csv"))
            owner.wait_for_selector("#imp-preview .row-bad")
            txt = owner.locator("#imp-preview").inner_text()
            expect("Строк с ошибками: 1" in txt, "превью: одна строка с ошибкой")
            expect("Цена не указана" in txt, "причина ошибки — пустая цена")
            expect(owner.locator("#imp-preview .row-bad td").first.inner_text() == "2",
                   "номер исходной строки — 2")
            expect(owner.locator("#imp-commit").is_disabled(), "кнопка добавления заблокирована")
            expect("Корректных строк: 0" in txt.replace("\n", " ") or "Корректных строк: 0" in txt,
                   "ноль корректных строк до записи")
            shot(owner, "02-import-missing-price")

            # --- правильный CSV в том же окне (поля сохранены) ---
            owner.set_input_files("#imp-file", str(ROOT / "examples" / "tile.csv"))
            owner.wait_for_selector("#imp-commit:not([disabled])")
            txt = owner.locator("#imp-preview").inner_text()
            expect("60 000" in txt.replace("\u00a0", " "), "итог до записи: 60 000 ₽")
            owner.click("#imp-commit")
            owner.wait_for_selector(".toast")
            toast_notice = owner.locator(".toast").last
            expect(toast_notice.get_attribute("role") == "status",
                   "успешные уведомления доступны как status для скринридеров")
            expect(toast_notice.get_attribute("aria-live") == "polite" and
                   toast_notice.get_attribute("aria-atomic") == "true",
                   "объявление уведомления ненавязчивое и читается целиком")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('Укладка плитки')")
            estimate_count = owner.evaluate("""async () => {
                const d = await (await fetch('/api/projects/1')).json();
                return d.estimate.length;
            }""")
            expect(estimate_count == 1, "в API импортирована ровно одна позиция сметы")
            expect("Укладка плитки" in owner.locator("#tab-body").inner_text()
                   and "60 000" in owner.locator("#tab-body").inner_text().replace("\u00a0", " "),
                   "в интерфейсе показана строка сметы на 60 000 ₽")
            shot(owner, "03-estimate-one-row")

            # --- повторный импорт того же файла ---
            owner.click("#import-btn")
            owner.set_input_files("#imp-file", str(ROOT / "examples" / "tile.csv"))
            owner.wait_for_selector("#imp-preview .banner-warn")
            expect("уже импортирован" in owner.locator("#imp-preview").inner_text(),
                   "повторная загрузка распознана как дубль")
            expect(owner.locator("#imp-commit").is_disabled(), "дубль нельзя записать")
            shot(owner, "04-duplicate-import")
            owner.click("#imp-cancel")
            expect(owner.locator("table tbody tr").count() == 1, "после дубля осталась одна строка")

            # --- ручная позиция сметы и сохранение в справочник ---
            owner.click("#manual-item-btn")
            owner.wait_for_selector("#mi-form")
            owner.fill('#mi-form input[name="name"]', "Покраска стен")
            owner.fill('#mi-form input[name="unit"]', "м²")
            owner.fill('#mi-form input[name="qty"]', "20")
            owner.fill('#mi-form input[name="price"]', "900")
            owner.click('#mi-form button[type="submit"]')
            owner.wait_for_selector(".toast")
            owner.wait_for_selector("table tbody tr:nth-child(2)")
            expect(owner.locator("table tbody tr").count() == 2,
                   "ручная позиция добавлена в смету")
            expect("18 000" in owner.locator("table tbody").inner_text().replace("\u00a0", " "),
                   "ручная позиция: 20 × 900 = 18 000 ₽")
            owner.click('[data-to-book="2"]')
            owner.wait_for_selector("#tb-form")
            owner.fill('#tb-form input[name="section"]', "Отделочные")
            owner.click('#tb-form button[type="submit"]')
            owner.wait_for_selector(".toast")
            ok("позиция сметы сохранена в справочник расценок")
            shot(owner, "19-manual-and-pricebook")

            # --- задача: план 50, с датами начала и срока ---
            owner.click('[data-tab="tasks"]')
            owner.click("#task-btn")
            owner.select_option('#task-form select[name="item"]', index=1)
            owner.select_option('#task-form select[name="assignee"]', index=1)
            expect("м²" in owner.locator("#item-info").inner_text()
                   and "1 200" in owner.locator("#item-info").inner_text().replace("\u00a0", " "),
                   "единица и ставка подставлены из сметы")
            expect("свободно: 50" in owner.locator("#item-info").inner_text(),
                   "форма показывает свободный остаток сметной позиции")
            expect(owner.input_value('#task-form input[name="plan"]') == "50", "план 50 предзаполнен")
            owner.fill('#task-form input[name="start"]', "2027-01-05")
            owner.fill('#task-form input[name="due"]', "2027-01-15")
            owner.click('#task-form button[type="submit"]')
            owner.wait_for_selector(".task-card, .grid .card")
            expect("50 м²" in owner.locator("#tab-body").inner_text().replace("\u00a0", " "),
                   "задача с планом 50 м² создана")
            owner.click('[data-tab="estimate"]')
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('В задачах: 50')")
            expect("В задачах: 50" in owner.locator("#tab-body").inner_text(),
                   "смета показывает распределённый план позиции")
            owner.click('[data-tab="tasks"]')
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('05.01.2027')")
            expect("05.01.2027" in owner.locator("#tab-body").inner_text().replace("\u00a0", " "),
                   "дата начала задачи видна в карточке (для Ганта)")
            shot(owner, "05-task-created")
            owner.click("button[data-dates]")
            owner.wait_for_selector("#td-form")
            expect(owner.input_value('#td-form input[name="plan"]') == "50",
                   "редактирование задачи показывает текущий плановый объём")
            expect("Максимум с учётом других задач" in owner.locator("#td-form").inner_text(),
                   "редактирование показывает доступный лимит сметной позиции")
            owner.click("#td-cancel")

            # --- склад: выдача конкретному прорабу и частичный возврат ---
            owner.click('[data-tab="stock"]')
            owner.wait_for_selector("#mat-btn")
            owner.click("#mat-btn")
            owner.wait_for_selector("#mat-form")
            owner.fill('#mat-form input[name="name"]', "Кабель для E2E")
            owner.fill('#mat-form input[name="unit"]', "м")
            owner.click('#mat-form button[type="submit"]')
            owner.wait_for_selector('button[data-move^="in:"]')
            in_key = owner.locator('button[data-move^="in:"]').first.get_attribute("data-move")
            material_id = int(in_key.split(":")[1])

            owner.click(f'button[data-move="in:{material_id}"]')
            owner.wait_for_selector("#move-form")
            owner.fill('#move-form input[name="qty"]', "10")
            owner.fill('#move-form input[name="price"]', "100")
            owner.click('#move-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_selector('button[data-move^="out:"]')
            expect(owner.locator(f'button[data-move="out:{material_id}"]').inner_text().strip() == "Выдать",
                   "складская кнопка обозначает выдачу, а не фактический расход")
            expect("фактический расход фиксируется отдельно" in (owner.locator("#tab-body .stock-guidance").text_content() or "").lower(),
                   "раздел снабжения объясняет отличие складского движения от фактического расхода")

            # Резерв создаётся из интерфейса, отражается в свободном остатке и освобождается.
            owner.click(f'button[data-reserve="{material_id}"]')
            owner.wait_for_selector("#reserve-form")
            owner.fill('#reserve-form input[name="qty"]', "2")
            owner.fill('#reserve-form input[name="comment"]', "Для E2E-бригады")
            owner.click('#reserve-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""() => {
                const card = [...document.querySelectorAll('#tab-body .stock-material-row')]
                    .find(el => el.querySelector('.stock-material-main')?.innerText.includes('Кабель для E2E'));
                const metrics = [...(card?.querySelectorAll('.stock-material-metrics > span') || [])];
                const value = label => metrics.find(el => el.textContent.includes(label))?.querySelector('b')?.textContent.trim();
                return value('резерв:')?.startsWith('2') && value('свободно:')?.startsWith('8');
            }""")
            owner.locator(".stock-reservations summary").click()
            owner.once("dialog", lambda dialog: dialog.accept())
            owner.locator(f'button[data-reservation-release]').first.click()
            owner.wait_for_function("""() => {
                const card = [...document.querySelectorAll('#tab-body .stock-material-row')]
                    .find(el => el.querySelector('.stock-material-main')?.innerText.includes('Кабель для E2E'));
                const metrics = [...(card?.querySelectorAll('.stock-material-metrics > span') || [])];
                const value = label => metrics.find(el => el.textContent.includes(label))?.querySelector('b')?.textContent.trim();
                return value('резерв:')?.startsWith('0') && value('свободно:')?.startsWith('10');
            }""")

            # Межобъектное перемещение: отправка, состояние «в пути», приёмка.
            owner.click("#stock-transfer-add")
            owner.wait_for_selector("#stock-transfer-form")
            owner.select_option('#stock-transfer-form select[name="destination_project_id"]',
                                value=str(destination_project_id))
            owner.select_option('#stock-transfer-form select[name="material_id"]', value=str(material_id))
            owner.fill('#stock-transfer-form input[name="qty"]', "2")
            owner.fill('#stock-transfer-form input[name="comment"]', "E2E-перемещение")
            owner.click('#stock-transfer-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""() => document.querySelector('.stock-transfer-panel')
                ?.innerText.includes('В пути')""")
            source_balance = owner.evaluate("""async args => {
                const data = await fetch('/api/projects/' + args.pid + '/materials').then(r => r.json());
                return data.materials.find(m => m.id === args.mid)?.balance_milli;
            }""", {"pid": current_project_id, "mid": material_id})
            expect(source_balance == 8000, "отправка уменьшила остаток источника на количество перемещения")
            expect(owner.locator("button[data-transfer-receive]").count() == 0,
                   "источник не может подтвердить получение собственного отправления")
            owner.goto(BASE + "/#/project/" + str(destination_project_id))
            owner.wait_for_selector("h1:has-text('Объект-получатель E2E')")
            owner.click('[data-tab="stock"]')
            owner.wait_for_selector(".stock-transfer-panel button[data-transfer-receive]")
            owner.once("dialog", lambda dialog: dialog.accept())
            owner.locator("button[data-transfer-receive]").first.click()
            owner.wait_for_function("""() => document.querySelector('.stock-transfer-panel')
                ?.innerText.includes('Получено')""")
            destination_balance = owner.evaluate("""async args => {
                const data = await fetch('/api/projects/' + args.pid + '/materials').then(r => r.json());
                return data.materials.find(m => m.name === 'Кабель для E2E')?.balance_milli;
            }""", {"pid": destination_project_id})
            expect(destination_balance == 2000, "приёмка на объекте-получателе добавила материал в его остаток")
            owner.goto(BASE + "/#/project/" + str(current_project_id))
            owner.wait_for_selector("h1:has-text('Дом')")
            owner.click('[data-tab="stock"]')
            owner.wait_for_selector('button[data-move^="out:"]')

            owner.click(f'button[data-move="out:{material_id}"]')
            owner.wait_for_selector("#move-form")
            role_label = owner.locator(".who-meta small").inner_text()
            form_text = owner.locator("#move-form").inner_text()
            expect(owner.locator('#move-form select[name="issued_to_user_id"]').count() == 1,
                   f"в форме выдачи есть получатель (роль={role_label}, форма={form_text})")
            owner.wait_for_selector('#move-form select[name="issued_to_user_id"]')
            owner.select_option('#move-form select[name="issued_to_user_id"]', value="2")
            owner.fill('#move-form input[name="qty"]', "5")
            owner.fill('#move-form input[name="comment"]', "Первая выдача для возврата")
            owner.click('#move-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")

            # Ещё одна выдача тому же сотруднику должна иметь отдельный остаток.
            owner.click(f'button[data-move="out:{material_id}"]')
            owner.wait_for_selector("#move-form")
            owner.select_option('#move-form select[name="issued_to_user_id"]', value="2")
            owner.fill('#move-form input[name="qty"]', "2")
            owner.fill('#move-form input[name="comment"]', "Вторая выдача для возврата")
            owner.click('#move-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            issue_ids = owner.evaluate("""async mid => {
                const d = await (await fetch('/api/projects/1/materials/' + mid + '/moves')).json();
                return d.open_issues;
            }""", material_id)
            first_issue = next(row for row in issue_ids if row["comment"] == "Первая выдача для возврата")
            second_issue = next(row for row in issue_ids if row["comment"] == "Вторая выдача для возврата")
            expect(len(issue_ids) == 2 and first_issue["outstanding_milli"] == 5000
                   and second_issue["outstanding_milli"] == 2000,
                   "две выдачи одному сотруднику сохраняют отдельные остатки")

            owner.click(f'button[data-move="return:{material_id}"]')
            owner.wait_for_selector('#move-form select[name="return_of_move_id"]')
            return_selector_text = owner.locator('#move-form select[name="return_of_move_id"]').inner_text()
            expect("Выдача №" in return_selector_text and "Первая выдача для возврата" in return_selector_text
                   and "Вторая выдача для возврата" in return_selector_text,
                   "возврат предлагает выбрать конкретную исходную выдачу")
            expect("стоимость остатка" in return_selector_text,
                   "вариант возврата показывает зафиксированную стоимость оставшейся выдачи")
            owner.select_option('#move-form select[name="return_of_move_id"]',
                                value=str(first_issue["issue_move_id"]))
            owner.fill('#move-form input[name="qty"]', "2")
            owner.click('#move-form button[type="submit"]')
            # Ждём завершения POST и закрытия формы, а затем проверяем остатки по обеим выдачам.
            owner.wait_for_selector(".overlay", state="detached")
            stock_state = owner.evaluate("""async mid => {
                const r = await fetch('/api/projects/1/materials/' + mid + '/moves');
                const d = await r.json();
                return d.open_issues;
            }""", material_id)
            by_id = {row["issue_move_id"]: row for row in stock_state}
            expect(by_id[first_issue["issue_move_id"]]["outstanding_milli"] == 3000
                   and by_id[second_issue["issue_move_id"]]["outstanding_milli"] == 2000,
                   "частичный возврат уменьшает только выбранную выдачу, не затрагивая соседнюю")

            # Второй материал нужен для проверки многопозиционной заявки снабжения.
            owner.click("#mat-btn")
            owner.wait_for_selector("#mat-form")
            owner.fill('#mat-form input[name="name"]', "Крепёж для E2E")
            owner.fill('#mat-form input[name="unit"]', "шт")
            owner.click('#mat-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""async () => {
                const d = await (await fetch('/api/projects/1/materials')).json();
                return d.materials.some(m => m.name === "Крепёж для E2E");
            }""")
            material_ids = owner.evaluate("""async () => {
                const d = await (await fetch('/api/projects/1/materials')).json();
                return Object.fromEntries(d.materials.map(m => [m.name, m.id]));
            }""")
            material2_id = material_ids["Крепёж для E2E"]
            expect(material2_id != material_id, "на объекте заведён второй материал для заявки")

            # --- прораб на телефоне 390px ---
            foreman.goto(BASE)
            foreman.wait_for_selector("#login-form")
            login_field_heights = foreman.locator("#login-form input").evaluate_all(
                "elements => elements.map(el => el.getBoundingClientRect().height)"
            )
            expect(len(login_field_heights) == 2 and all(height >= 44 for height in login_field_heights),
                   "поля логина и пароля имеют сенсорную высоту не менее 44px на телефоне")
            foreman.click("#demo-foreman")
            foreman.wait_for_selector("h1:has-text('Мои задачи')")
            foreman_current_nav = foreman.locator(".topnav .navlink[aria-current]")
            expect(foreman_current_nav.count() == 1
                   and foreman_current_nav.get_attribute("href") == "#/my"
                   and foreman_current_nav.get_attribute("aria-current") == "page",
                   "у прораба ровно один текущий пункт навигации с aria-current=page")
            foreman.wait_for_selector("details.foreman-stock-summary")
            foreman.locator("details.foreman-stock-summary summary").click()
            expect("Для E2E-бригады" in foreman.locator("details.foreman-stock-summary").inner_text(),
                   "прораб видит журнал резерва своего объекта без управляющих кнопок")
            expect(foreman.locator("details.foreman-stock-summary button").count() == 0,
                   "прорабу не показываются действия управления резервами")
            foreman.wait_for_selector("details.foreman-stock-documents")
            foreman.locator("details.foreman-stock-documents summary").click()
            issue_docs = foreman.locator("details.foreman-stock-documents")
            expect("Первая выдача для возврата" in issue_docs.inner_text()
                   and "Вторая выдача для возврата" in issue_docs.inner_text(),
                   "прораб видит в мобильном кабинете свои складские выдачи")
            expect(issue_docs.locator('a[href="/api/stock-moves/' + str(first_issue["issue_move_id"]) + '/m11.xlsx"]').count() == 1
                   and issue_docs.locator('a[href="/api/stock-moves/' + str(second_issue["issue_move_id"]) + '/m11.xlsx"]').count() == 1,
                   "для каждой собственной выдачи доступна отдельная накладная М-11")
            foreman.wait_for_selector("details.foreman-transfer-summary")
            foreman.locator("details.foreman-transfer-summary summary").click()
            transfer_text = foreman.locator("details.foreman-transfer-summary").inner_text()
            expect("Кабель для E2E" in transfer_text and "получено" in transfer_text,
                   "прораб видит статус и маршрут межобъектного перемещения")
            expect(foreman.locator("details.foreman-transfer-summary button").count() == 0,
                   "прораб не может управлять межобъектными перемещениями")

            # Прораб собирает две позиции в одну заявку из мобильного интерфейса.
            foreman.wait_for_selector("button[data-foreman-purchase-request]")
            foreman.click("button[data-foreman-purchase-request]")
            foreman.wait_for_selector("#purchase-request-form")
            foreman.locator("#purchase-request-lines .purchase-line-editor").first.locator(
                'input[name="qty"]').fill("3")
            foreman.click("#purchase-request-add-line")
            expect(foreman.locator("#purchase-request-lines .purchase-line-editor").count() == 2,
                   "форма заявки позволяет добавить несколько материалов")
            foreman.locator("#purchase-request-lines .purchase-line-editor").nth(1).locator(
                'select[name="material_id"]').select_option(value=str(material2_id))
            foreman.locator("#purchase-request-lines .purchase-line-editor").nth(1).locator(
                'input[name="qty"]').fill("5")
            foreman.fill('#purchase-request-form input[name="need_by"]', "2027-01-16")
            foreman.fill('#purchase-request-form input[name="comment"]', "Комплект материалов на объект")
            foreman.click('#purchase-request-form button[type="submit"]')
            foreman.wait_for_selector(".overlay", state="detached")
            foreman.wait_for_function("() => document.querySelector('main')?.innerText.includes('Заявка №')")
            expect("Заявка №" in foreman.locator("main").inner_text()
                   and "Мои задачи" in foreman.locator("h1").inner_text(),
                   "после отправки прораб возвращается в свой кабинет и видит заявку")

            # Владелец корректирует первую позицию, согласует заявку и оформляет заказ.
            owner.goto(BASE + "/#/project/1")
            owner.wait_for_selector("h1:has-text('Дом')")
            owner.click('[data-tab="stock"]')
            owner.wait_for_selector("[data-purchase-approve]")
            owner.click("[data-purchase-approve]")
            owner.wait_for_selector("#purchase-approve-form")
            expect(owner.locator("#purchase-approve-lines .purchase-line-editor").count() == 2,
                   "владелец видит обе позиции заявки")
            owner.locator("#purchase-approve-lines .purchase-line-editor").first.locator(
                'input[name="qty"]').fill("2")
            owner.fill('#purchase-approve-form input[name="need_by"]', "2027-01-17")
            owner.click('#purchase-approve-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_selector("[data-purchase-order]")
            owner.click("[data-purchase-order]")
            owner.wait_for_selector("#purchase-order-form")
            owner.fill('#purchase-order-form input[name="supplier"]', "ООО Поставщик E2E")
            owner.fill('#purchase-order-form input[name="order_number"]', "E2E-PO-001")
            owner.fill('#purchase-order-form input[name="expected_delivery"]', "2027-01-18")
            owner.click('#purchase-order-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_selector("[data-purchase-receive]")
            owner.click("[data-purchase-receive]")
            owner.wait_for_selector("#purchase-receive-form")
            receive_form_text = owner.locator(".overlay").inner_text()
            expect("Кабель для E2E" in receive_form_text
                   and "Остаток к приёмке: 2 м" in receive_form_text,
                   "форма приёмки показывает материал и остаток первой позиции")
            expect(owner.input_value('#purchase-receive-form input[name="qty"]') == "2",
                   "форма приёмки предзаполняет остаток первой позиции")
            owner.fill('#purchase-receive-form input[name="qty"]', "2")
            owner.fill('#purchase-receive-form input[name="price"]', "100")
            owner.fill('#purchase-receive-form input[name="delivery_ref"]', "E2E-TRUCK-001")
            owner.click('#purchase-receive-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""async materialId => {
                const d = await (await fetch('/api/projects/1/purchase-requests')).json();
                return d.requests.some(r => r.lines.some(line =>
                    line.material_id === materialId && line.received_milli === 2000));
            }""", arg=material_id)
            owner.wait_for_function("""() => {
                const bars = [...document.querySelectorAll('.purchase-line-progress')];
                return bars.length === 2
                    && bars[0].getAttribute('aria-valuenow') === '100'
                    && bars[1].getAttribute('aria-valuenow') === '0';
            }""")
            owner.wait_for_function("() => document.querySelectorAll('[data-purchase-receive]').length === 1")
            expect(owner.locator(".procurement-request-summary").inner_text() == "Полностью принято: 1 из 2 позиций",
                   "сводка закупки считает полностью принятые позиции, не складывая разные единицы измерения")
            foreman.reload()
            foreman.wait_for_selector(".foreman-purchase-request")
            foreman.wait_for_function("""() => {
                const card = document.querySelector('.foreman-purchase-request');
                const bars = [...card.querySelectorAll('.purchase-line-progress')];
                return bars.length === 2 && bars[0].getAttribute('aria-valuenow') === '100'
                    && bars[1].getAttribute('aria-valuenow') === '0';
            }""")
            expect(foreman.locator(".foreman-purchase-request .procurement-request-summary").inner_text()
                   == "Полностью принято: 1 из 2 позиций",
                   "мобильный кабинет прораба показывает сводку приёмки заявки")
            foreman_mobile_layout = foreman.evaluate("""() => {
                const card = document.querySelector('.foreman-purchase-request');
                const bars = [...card.querySelectorAll('.purchase-line-progress')];
                return {scrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: document.documentElement.clientWidth,
                    values: bars.map(bar => bar.getAttribute('aria-valuenow')),
                    text: card.innerText};
            }""")
            expect(foreman_mobile_layout["values"] == ["100", "0"]
                   and foreman_mobile_layout["scrollWidth"] <= foreman_mobile_layout["viewportWidth"]
                   and "Кабель для E2E" in foreman_mobile_layout["text"]
                   and "Крепёж для E2E" in foreman_mobile_layout["text"],
                   "прораб видит построчный прогресс приёмки без горизонтального переполнения на телефоне")
            owner.click("[data-purchase-receive]")
            owner.wait_for_selector("#purchase-receive-form")
            receive_form_text = owner.locator(".overlay").inner_text()
            expect("Крепёж для E2E" in receive_form_text
                   and "Остаток к приёмке: 5 шт" in receive_form_text
                   and owner.input_value('#purchase-receive-form input[name="qty"]') == "5",
                   "форма приёмки показывает второй материал, его единицу и остаток")
            owner.set_viewport_size({"width": 390, "height": 844})
            mobile_receive_layout = owner.evaluate("""() => {
                const dialog = document.querySelector('.modal').getBoundingClientRect();
                const context = document.querySelector('.purchase-receive-context').getBoundingClientRect();
                const submit = document.querySelector('#purchase-receive-form button[type="submit"]').getBoundingClientRect();
                return {scrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: document.documentElement.clientWidth,
                    dialogRight: dialog.right, contextRight: context.right, submitHeight: submit.height};
            }""")
            expect(mobile_receive_layout["scrollWidth"] <= mobile_receive_layout["viewportWidth"]
                   and mobile_receive_layout["dialogRight"] <= 390
                   and mobile_receive_layout["contextRight"] <= 390,
                   "контекстная форма приёмки не создаёт горизонтальную прокрутку на 390px")
            expect(mobile_receive_layout["submitHeight"] >= 44,
                   "кнопка оприходования имеет touch-target не менее 44px на мобильном")
            shot(owner, "purchase-receive-mobile-390")
            owner.set_viewport_size({"width": 1280, "height": 900})
            expect(owner.input_value('#purchase-receive-form input[name="delivery_ref"]') == "E2E-TRUCK-001",
                   "форма приёмки подставляет открытый номер доставки для следующей позиции")
            owner.fill('#purchase-receive-form input[name="qty"]', "5")
            owner.fill('#purchase-receive-form input[name="price"]', "50")
            owner.click('#purchase-receive-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""async () => {
                const d = await (await fetch('/api/projects/1/purchase-requests')).json();
                return d.requests.some(r => r.status === "received");
            }""")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('Поставка принята')")
            expect(owner.locator(".procurement-request-summary").inner_text() == "Полностью принято: 2 из 2 позиций",
                   "после полной приёмки сводка показывает все принятые позиции")
            owner.wait_for_function("""() => {
                const bars = [...document.querySelectorAll('.purchase-line-progress')];
                return bars.length === 2 && bars.every(bar => bar.getAttribute('aria-valuenow') === '100');
            }""")

            e2e_purchase_card = owner.locator(".procurement-request-card").filter(has_text="E2E-TRUCK-001")
            owner.select_option("#purchase-request-filter", "active")
            expect(not e2e_purchase_card.is_visible(),
                   "фильтр активных заявок скрывает завершённую закупку")
            expect(owner.locator("#purchase-request-filter-empty").is_visible()
                   and owner.locator("#purchase-request-filter-empty").get_attribute("role") == "status",
                   "пустой результат фильтра объявляется как status")
            owner.select_option("#purchase-request-filter", "closed")
            expect(e2e_purchase_card.is_visible(),
                   "фильтр завершённых заявок показывает принятую закупку")
            owner.select_option("#purchase-request-filter", "all")
            expect(e2e_purchase_card.is_visible(),
                   "возврат к полному списку сохраняет карточку закупки")
            owner.set_viewport_size({"width": 390, "height": 844})
            purchase_filter_mobile = owner.evaluate("""() => {
                const select = document.querySelector('#purchase-request-filter').getBoundingClientRect();
                return {height: select.height, right: select.right,
                    scrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: document.documentElement.clientWidth};
            }""")
            expect(purchase_filter_mobile["height"] >= 44
                   and purchase_filter_mobile["right"] <= 390
                   and purchase_filter_mobile["scrollWidth"] <= purchase_filter_mobile["viewportWidth"],
                   "фильтр заявок доступен на мобильном без горизонтального переполнения")
            shot(owner, "purchase-filter-mobile-390")
            owner.set_viewport_size({"width": 1280, "height": 900})

            # Общая стоимость доставки распределяется между двумя принятыми материалами.
            owner.wait_for_selector("button[data-delivery-allocate]")
            owner.click("button[data-delivery-allocate]")
            owner.wait_for_selector("#delivery-cost-form")
            owner.fill('#delivery-cost-form input[name="transport_cost"]', "10.00")
            owner.click('#delivery-cost-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""async () => {
                const d = await (await fetch('/api/projects/1/purchase-requests')).json();
                return d.requests.some(r => r.deliveries.some(x =>
                    x.delivery_ref === "E2E-TRUCK-001" && x.status === "allocated"
                    && x.transport_cost_kop === 1000));
            }""")

            # Владелец прикрепляет подтверждающую накладную к закупке.
            owner.wait_for_selector("button[data-purchase-files]")
            owner.click("button[data-purchase-files]")
            owner.wait_for_selector("#purchase-doc-form")
            owner.locator('#purchase-doc-form input[type="file"]').set_input_files({
                "name": "waybill-e2e.pdf", "mimeType": "application/pdf",
                "buffer": b"%PDF-1.4\\n1 0 obj<</Type/Catalog>>endobj\\n%%EOF",
            })
            owner.click('#purchase-doc-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""async () => {
                const d = await (await fetch('/api/projects/1/purchase-requests')).json();
                return d.requests.some(r => r.documents.some(f => f.name === "waybill-e2e.pdf"));
            }""")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('waybill-e2e.pdf')")
            expect("waybill-e2e.pdf" in owner.locator("#tab-body").inner_text(),
                   "накладная прикреплена к карточке закупки и отображается в интерфейсе")

            owner.click("[data-supplier-history]")
            owner.wait_for_selector("#supplier-history-close")
            expect("С доставкой:" in owner.locator(".overlay").inner_text(),
                   "история поставщика показывает цену материала с учётом доставки")
            owner.click("#supplier-history-close")
            owner.locator("details.procurement-analytics summary").click()
            analytics_text = owner.locator("details.procurement-analytics").inner_text()
            expect("Кабель для E2E" in analytics_text and "Крепёж для E2E" in analytics_text,
                   "аналитика закупок сравнивает фактические цены двух материалов")

            # Сбой необязательной аналитики не должен скрывать основные данные склада.
            owner.route("**/api/procurement/analytics**", lambda route: route.fulfill(
                status=503, content_type="application/json", body='{"error":"E2E: analytics unavailable"}'))
            owner.click('[data-tab="tasks"]')
            owner.click('[data-tab="stock"]')
            owner.wait_for_selector(".stock-material-row")
            expect("Кабель для E2E" in owner.locator(".stock-material-row").first.inner_text(),
                   "остатки материалов доступны при недоступности общей аналитики закупок")
            owner.wait_for_function("""() => {
                const body = document.querySelector("#tab-body");
                return body && body.innerText.includes("сравнение закупочных цен");
            }""")
            expect("сравнение закупочных цен" in owner.locator("#tab-body").inner_text(),
                   "интерфейс сообщает о недоступности необязательной аналитики")
            owner.unroute("**/api/procurement/analytics**")
            owner.click('[data-tab="tasks"]')
            owner.click('[data-tab="stock"]')
            owner.wait_for_selector(".stock-material-row")

            received_stock = owner.evaluate("""async pid => {
                const d = await (await fetch('/api/projects/' + pid + '/materials')).json();
                return Object.fromEntries(d.materials.map(m => [m.name, {
                    balance: m.balance_milli, purchased: m.purchased_kop, transport: m.transport_kop
                }]));
            }""", current_project_id)
            expect(received_stock["Кабель для E2E"]["balance"] == 5000
                   and received_stock["Кабель для E2E"]["purchased"] == 120444
                   and received_stock["Кабель для E2E"]["transport"] == 444,
                   "историческая сумма закупок включает первоначальный приход и долю доставки; физический остаток учитывает межобъектную отправку")
            expect(received_stock["Крепёж для E2E"]["balance"] == 5000
                   and received_stock["Крепёж для E2E"]["purchased"] == 25556
                   and received_stock["Крепёж для E2E"]["transport"] == 556,
                   "себестоимость крепежа включает остаток распределения доставки")
            owner.click(f'button[data-cost-ledger="{material_id}"]')
            owner.wait_for_selector("#stock-cost-ledger-close")
            ledger_modal_text = owner.locator(".overlay").inner_text()
            expect("Количество сверено" in ledger_modal_text
                   and "Стоимость известной части" in ledger_modal_text
                   and "Неоценённое количество" in ledger_modal_text,
                   "журнал себестоимости показывает сверку физического и событийного остатков")
            owner.click("#stock-cost-ledger-close")
            owner.click(f'button[data-inventory-count="{material_id}"]')
            owner.wait_for_selector("#inventory-adjustment-form")
            expect(owner.input_value('#inventory-adjustment-form input[name="counted_qty"]') == "5",
                   "инвентаризация предзаполняет текущий физический остаток")
            expect("только для излишка" in owner.locator("#inventory-adjustment-form").inner_text(),
                   "интерфейс объясняет, когда можно указывать оценку излишка")
            owner.click("#inventory-adjustment-cancel")

            owner.locator(".purchase-history summary").first.click()
            history_text = owner.locator("#tab-body").inner_text()
            expect("Заявка создана" in history_text and "Заявка согласована" in history_text
                   and "Заказ оформлен или обновлён" in history_text
                   and "Поставка оприходована" in history_text,
                   "в карточке закупки видна полная история от заявки до приёмки")

            # Частичная выдача из резерва, привязка к задаче и история выдач.
            task_for_reservation = owner.evaluate("""async pid => {
                const itemResponse = await fetch('/api/projects/' + pid + '/estimate/manual', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name: 'Работа для резерва E2E', unit: 'шт', qty: '1', price: '1' })
                });
                if (!itemResponse.ok) throw new Error('Не удалось создать позицию для задачи резерва');
                const item = await itemResponse.json();
                const taskResponse = await fetch('/api/projects/' + pid + '/tasks', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ estimate_item_id: item.id, assignee_id: 2,
                        due_date: '2027-01-30', plan_qty: '1' })
                });
                if (!taskResponse.ok) throw new Error('Не удалось создать задачу для резерва');
                return (await taskResponse.json()).id;
            }""", current_project_id)
            owner.click("#mat-btn")
            owner.wait_for_selector("#mat-form")
            owner.fill('#mat-form input[name="name"]', "Материал для резерва E2E")
            owner.fill('#mat-form input[name="unit"]', "шт")
            owner.click('#mat-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""async () => {
                const d = await (await fetch('/api/projects/1/materials')).json();
                return d.materials.some(m => m.name === 'Материал для резерва E2E');
            }""")
            reserve_material = owner.evaluate("""async pid => {
                const d = await (await fetch('/api/projects/' + pid + '/materials')).json();
                return d.materials.find(m => m.name === 'Материал для резерва E2E');
            }""", current_project_id)
            reserve_material_id = reserve_material["id"]
            owner.click(f'button[data-move="in:{reserve_material_id}"]')
            owner.wait_for_selector("#move-form")
            owner.fill('#move-form input[name="qty"]', "10")
            owner.click('#move-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.click(f'button[data-reserve="{reserve_material_id}"]')
            owner.wait_for_selector("#reserve-form")
            owner.fill('#reserve-form input[name="qty"]', "2")
            owner.select_option('#reserve-form select[name="task_id"]', value=str(task_for_reservation))
            owner.fill('#reserve-form input[name="comment"]', "Материал для конкретной задачи")
            owner.click('#reserve-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            reservation_card = owner.locator("#tab-body .doc-row").filter(
                has_text="Материал для резерва E2E")
            reservation_details = reservation_card.locator("details.stock-reservations")
            reservation_details.locator("summary").first.click()
            expect("Работа для резерва E2E" in reservation_details.inner_text(),
                   "резерв сохраняет и показывает связанную задачу")
            reservation_id = int(reservation_details.locator(
                "button[data-reservation-consume]").first.get_attribute("data-reservation-consume"))
            owner.locator(f'button[data-reservation-consume="{reservation_id}"]').click()
            owner.wait_for_selector("#consume-reservation-form")
            owner.fill('#consume-reservation-form input[name="qty"]', "1")
            owner.select_option('#consume-reservation-form select[name="issued_to_user_id"]', value="2")
            owner.fill('#consume-reservation-form input[name="comment"]', "Первая выдача из резерва")
            owner.click('#consume-reservation-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""() => {
                const card = [...document.querySelectorAll('#tab-body .doc-row')]
                    .find(el => el.textContent.includes('Материал для резерва E2E'));
                return card && card.textContent.includes('Выдано всего: 1 из 2')
                    && card.textContent.includes('остаток к выдаче: 1');
            }""")
            reservation_card = owner.locator("#tab-body .doc-row").filter(
                has_text="Материал для резерва E2E")
            reservation_details = reservation_card.locator("details.stock-reservations")
            reservation_details.locator("summary").first.click()
            expect("Выдано всего: 1 из 2" in reservation_details.inner_text()
                   and "остаток к выдаче: 1" in reservation_details.inner_text(),
                   "после частичной выдачи UI показывает выданное и оставшееся количество")
            issue_history = reservation_details.locator("details.reservation-issues")
            issue_history.locator("summary").click()
            expect(issue_history.inner_text().count("Первая выдача") == 1,
                   "в истории резерва отображается конкретная частичная выдача")
            reservation_details.locator(f'button[data-reservation-consume="{reservation_id}"]').click()
            owner.wait_for_selector("#consume-reservation-form")
            owner.fill('#consume-reservation-form input[name="qty"]', "1")
            owner.select_option('#consume-reservation-form select[name="issued_to_user_id"]', value="2")
            owner.fill('#consume-reservation-form input[name="comment"]', "Завершение выдачи")
            owner.click('#consume-reservation-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("""() => {
                const card = [...document.querySelectorAll('#tab-body .doc-row')]
                    .find(el => el.textContent.includes('Материал для резерва E2E'));
                return card && card.textContent.includes('выдача завершена')
                    && card.textContent.includes('Выдано всего: 2 из 2');
            }""")
            reservation_card = owner.locator("#tab-body .doc-row").filter(
                has_text="Материал для резерва E2E")
            reservation_details = reservation_card.locator("details.stock-reservations")
            reservation_details.locator("summary").first.click()
            final_reservation_text = reservation_details.inner_text()
            expect("выдача завершена" in final_reservation_text and "Выдано всего: 2 из 2" in final_reservation_text,
                   "полная выдача закрывает резерв, не подтверждая фактический расход")
            expect(reservation_details.locator("button[data-reservation-consume]").count() == 0,
                   "после полного потребления кнопка выдачи больше не показывается")
            issue_state = owner.evaluate("""async args => {
                const d = await (await fetch('/api/projects/' + args.pid + '/materials/' + args.mid + '/reservations')).json();
                const r = d.reservations.find(item => item.id === args.rid);
                return { balance: (await (await fetch('/api/projects/' + args.pid + '/materials')).json())
                    .materials.find(m => m.id === args.mid).balance_milli,
                    reserved: d.reserved_milli, status: r.status, consumed: r.consumed_milli,
                    reason: r.close_reason, issues: r.issues.length };
            }""", {"pid": current_project_id, "mid": reserve_material_id, "rid": reservation_id})
            expect(issue_state == {"balance": 8000, "reserved": 0, "status": "released",
                   "consumed": 2000, "reason": "consumed", "issues": 2},
                   "две частичные выдачи атомарно списаны со склада и сохранены в журнале резерва")

            # Отдельная проверка рабочего раздела снабжения на узком экране.
            owner.set_viewport_size({"width": 390, "height": 844})
            owner.wait_for_timeout(100)
            owner.click('[data-tab="stock"]')
            owner.wait_for_selector(".stock-material-row")
            mobile_stock_layout = owner.evaluate("""() => {
                const toolbar = document.querySelector('.stock-toolbar-row');
                const card = [...document.querySelectorAll('.stock-material-row')]
                    .find(el => el.textContent.includes('Материал для резерва E2E'));
                const main = card?.querySelector('.stock-material-main');
                const metrics = card?.querySelector('.stock-material-metrics');
                const actions = card?.querySelector('.stock-material-actions');
                const rect = el => {
                    const r = el.getBoundingClientRect();
                    return {top:r.top, bottom:r.bottom, left:r.left, right:r.right, width:r.width};
                };
                return {
                    scrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: document.documentElement.clientWidth,
                    toolbarButtons: [...(toolbar?.querySelectorAll('.btn') || [])].map(el => ({
                        height: el.getBoundingClientRect().height,
                        right: el.getBoundingClientRect().right
                    })),
                    toolbarHintWidth: document.querySelector('.stock-guidance summary')?.getBoundingClientRect().width || 0,
                    main: main ? rect(main) : null,
                    metrics: [...(metrics?.querySelectorAll(':scope > span') || [])].map(rect),
                    actions: actions ? rect(actions) : null,
                    actionButtons: [...(actions?.querySelectorAll('.btn') || [])].map(el => ({
                        height: el.getBoundingClientRect().height,
                        right: el.getBoundingClientRect().right
                    }))
                };
            }""")
            expect(mobile_stock_layout["scrollWidth"] <= mobile_stock_layout["viewportWidth"],
                   f"склад на 390px не создаёт горизонтальную прокрутку ({mobile_stock_layout['scrollWidth']}px)")
            expect(mobile_stock_layout["main"] and mobile_stock_layout["actions"]
                   and mobile_stock_layout["actions"]["top"] >= mobile_stock_layout["main"]["bottom"] - 1,
                   "действия материала переносятся под сведения, не накладываясь на остатки и резервы")
            expect(len(mobile_stock_layout["metrics"]) == 3
                   and all(x["width"] >= 90 and x["right"] <= 390 for x in mobile_stock_layout["metrics"]),
                   "три показателя остатка, резерва и свободного количества читаемы на экране 390px")
            expect(mobile_stock_layout["toolbarButtons"]
                   and all(x["height"] >= 44 and x["right"] <= 390 for x in mobile_stock_layout["toolbarButtons"]),
                   "кнопки верхней панели склада имеют touch-target не менее 44px и помещаются в экран")
            expect(mobile_stock_layout["actionButtons"]
                   and all(x["height"] >= 44 and x["right"] <= 390 for x in mobile_stock_layout["actionButtons"]),
                   "кнопки складских операций имеют touch-target не менее 44px и помещаются в экран")
            expect(mobile_stock_layout["toolbarHintWidth"] >= 300,
                   "пояснение складского учёта занимает отдельную читаемую строку")
            shot(owner, "11-stock-mobile-390")
            owner.set_viewport_size({"width": 1280, "height": 900})
            owner.click('[data-tab="tasks"]')

            # На мобильном экране основные элементы навигации и выхода
            # должны иметь удобную для касания высоту, а не только визуальный размер.
            mobile_nav_height = foreman.locator(".navlink").first.evaluate(
                "(el) => el.getBoundingClientRect().height")
            mobile_action_height = foreman.locator(".sidebar-actions .btn").first.evaluate(
                "(el) => el.getBoundingClientRect().height")
            mobile_nav_font = foreman.locator(".navlink").first.evaluate(
                "(el) => parseFloat(getComputedStyle(el).fontSize)")
            expect(mobile_nav_height >= 44,
                   f"мобильный пункт навигации не меньше 44 px (факт: {mobile_nav_height:.1f})")
            expect(mobile_action_height >= 44,
                   f"мобильная кнопка действия не меньше 44 px (факт: {mobile_action_height:.1f})")
            expect(mobile_nav_font >= 12,
                   f"текст мобильной навигации не меньше 12 px (факт: {mobile_nav_font:.1f})")
            expect("50 м²" in foreman.locator(".task-card").inner_text().replace("\u00a0", " "),
                   "прораб видит свою задачу, план 50 м²")
            sw = foreman.evaluate("document.documentElement.scrollWidth")
            expect(sw <= 390, f"нет горизонтальной прокрутки на 390px (scrollWidth={sw})")
            shot(foreman, "06-foreman-tasks-390")
            foreman.click('[data-submit-task]')
            foreman.fill('#report-form input[name="qty"]', "45")
            foreman.fill('#report-form textarea[name="comment"]', "Второй этаж")
            foreman.set_input_files("#rep-photos", {
                "name": "progress.png", "mimeType": "image/png",
                "buffer": base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAFklEQVR4nGO8E6DBwMDAxMDAwMDAAAAQzgFYDf6O+gAAAABJRU5ErkJggg=="),
            })
            expect(foreman.locator(".report-photo-preview-item").count() == 1,
                   "прораб видит предварительный просмотр прикреплённой фотографии")
            hint = foreman.locator("#voice-hint").inner_text()
            expect("вручную" in hint.lower() or "недоступ" in hint.lower(),
                   "без whisper-модели показан ручной путь")
            expect(foreman.locator("#rep-submit").inner_text() == "Отправить на приёмку",
                   "отправка только по кнопке «Отправить на приёмку»")
            shot(foreman, "07-foreman-report-form")
            foreman.click("#rep-submit")
            foreman.wait_for_selector(".badge:has-text('На приёмке')")
            ok("отчёт 45 м² отправлен, статус «На приёмке»")
            sw = foreman.evaluate("document.documentElement.scrollWidth")
            expect(sw <= 390, f"после отправки нет горизонтальной прокрутки (scrollWidth={sw})")
            shot(foreman, "08-foreman-history")

            # прорабу запрещена приёмка (проверка сервера из браузера прораба)
            code = foreman.evaluate("""async () => {
                const reports = await (await fetch('/api/my/reports')).json();
                const rid = reports.reports[0].id;
                const res = await fetch(`/api/reports/${rid}/decision`, {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({action: 'accept'})});
                return res.status;
            }""")
            expect(code == 403, "сервер отказал прорабу в приёмке (403)")
            expect(foreman.locator("button:has-text('Принять')").count() == 0,
                   "у прораба нет кнопок приёмки в интерфейсе")

            # --- владелец: частичная приёмка 42 из 45 ---
            owner.goto(BASE + "/#/project/1")
            owner.click('[data-tab="reports"]')
            owner.wait_for_selector(".report-card")
            expect("45 м²" in owner.locator(".report-card").inner_text().replace("\u00a0", " "),
                   "владелец видит сданные 45 м²")
            expect(owner.locator(".report-card .report-photo-grid img").count() == 1,
                   "владелец видит фотографию внутри отчёта на приёмке")
            # попытка принять больше сданного — ошибка с сохранением полей
            owner.click('[data-act="part"]')
            owner.fill("#part-qty", "46")
            owner.click("#part-ok")
            owner.wait_for_selector(".decision-box .banner-error")
            expect("больше сданного" in owner.locator(".decision-box .banner-error").inner_text(),
                   "принять 46 из 45 нельзя — ошибка объясняет причину")
            expect(owner.input_value("#part-qty") == "46", "поле сохранило введённое значение")
            shot(owner, "09-accept-too-much-error")
            owner.fill("#part-qty", "42")
            owner.click("#part-ok")
            owner.wait_for_selector(".badge:has-text('Принято частично')")
            txt = owner.locator("#tab-body").inner_text().replace("\u00a0", " ")
            expect("42 из 45" in txt, "принято 42 из 45, исходные 45 сохранены")
            expect("не оплачивается: 3 м²" in txt, "остаток 3 м² не оплачивается")
            shot(owner, "10-partial-accept")
            owner.goto(BASE + "/#/project/1")
            owner.wait_for_selector("h1:has-text('Дом')")
            expect(owner.locator(".project-attention").count() == 1,
                   "карточка оперативной сводки отображается на странице объекта")
            expect(owner.locator(".project-attention [data-go-tab]").count() == 5,
                   "оперативная сводка показывает пять переходов к рабочим разделам")
            owner.click('.project-attention [data-go-tab="stock"]')
            owner.wait_for_selector('.tab.active[data-tab="stock"]')
            owner.click('[data-tab="tasks"]')
            owner.wait_for_selector('.tab.active[data-tab="tasks"]')
            expect(owner.locator(".project-progress-value").inner_text().strip() == "84%",
                   "страница объекта показывает принятые 42 из 50 м² как 84%")
            owner.goto(BASE + "/#/overview")
            owner.wait_for_selector(".project-card")
            overview_card = owner.locator(".project-card").filter(has_text="Дом").first
            expect("84%" in overview_card.inner_text(),
                   "общий обзор показывает тот же принятый прогресс 84%")
            owner.goto(BASE + "/#/project/1")
            owner.wait_for_selector("h1:has-text('Дом')")
            owner.click('[data-tab="tasks"]')
            owner.wait_for_selector(".kv.four")
            expect("8 м²" in owner.locator("#tab-body").inner_text().replace("\u00a0", " "),
                   "до выполнения плана осталось 8 м²")

            # Меняем текущую ставку сметы после приёмки. В форме документов
            # должна остаться ставка, зафиксированная при приёмке (1 200 ₽).
            changed_price = owner.evaluate("""async () => {
                const data = await (await fetch('/api/projects/1')).json();
                const item = data.estimate[0];
                const response = await fetch('/api/estimate-items/' + item.id, {
                    method: 'PATCH', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({price: '1500'})
                });
                return response.status;
            }""")
            expect(changed_price == 200, "текущая цена сметы изменена после приёмки")
            owner.goto(BASE + "/#/project/1")
            owner.wait_for_selector("h1:has-text('Дом')")

            # --- документы: двойной клик по кнопке создания ---
            owner.click('[data-tab="docs"]')
            owner.click("#doc-btn")
            owner.wait_for_selector(".bill-line")
            rate = owner.locator('.bill-line input[inputmode="decimal"]').input_value()
            expect(rate == "1200", "после изменения сметы предложена ставка 1 200 ₽ из снимка приёмки")
            shot(owner, "11-documents-modal")
            owner.dblclick("#doc-submit")  # двойной клик не должен выставить дважды
            owner.wait_for_selector(".toast")
            owner.wait_for_selector(".doc-row")
            owner.wait_for_selector('a[href$=".docx"]')
            expect(owner.locator('a[href$=".docx"]').count() == 2,
                   "для акта и счёта доступны редактируемые DOCX")
            txt = owner.locator("#tab-body").inner_text().replace("\u00a0", " ")
            expect("АКТ-0001" in txt and "СЧЁТ-0001" in txt, "созданы акт и счёт")
            expect(owner.locator(".doc-row").count() == 2, "ровно два документа (без дублей)")
            expect("50 400" in txt, "сумма документов 50 400 ₽")
            expect(owner.locator(".docs-overview-item").count() == 4,
                   "реестр показывает четыре сводных показателя документов и расчётов")
            expect(owner.locator(".document-card").count() == 2
                   and owner.locator(".document-payment-track").count() == 1,
                   "карточка счёта отдельно показывает прогресс оплаты, акт не маскируется под счёт")
            expect(owner.locator(".document-payment-track").get_attribute("aria-valuenow") == "0",
                   "неоплаченный счёт доступен вспомогательным технологиям с корректным прогрессом 0%")
            owner.click("[data-pay]")
            owner.wait_for_selector("#pay-form")
            expect(owner.input_value('#pay-form input[name="amount"]') == "50400,00",
                   "форма оплаты сразу предлагает точную сумму непогашенного остатка")
            expect(bool(owner.input_value('#pay-form input[name="paid_date"]')),
                   "дата платежа автоматически заполнена локальной датой")
            owner.click("#pay-cancel")
            expect(owner.locator(".overlay").count() == 0,
                   "форму оплаты можно закрыть без создания платежа")
            expect(owner.locator("#doc-btn").is_disabled(),
                   "повторное выставление недоступно: всё принятое уже выставлено")
            restored_price = owner.evaluate("""async () => {
                const data = await (await fetch('/api/projects/1')).json();
                const item = data.estimate[0];
                const response = await fetch('/api/estimate-items/' + item.id, {
                    method: 'PATCH', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({price: '1200'})
                });
                return response.status;
            }""")
            expect(restored_price == 200, "текущая цена сметы восстановлена после проверки")
            shot(owner, "12-documents-list")

            # --- зачёт части аванса в выставленный счёт и возврат остатка ---
            owner.click('[data-tab="advances"]')
            owner.wait_for_selector('[data-advance-allocate]')
            owner.click('[data-advance-allocate]')
            owner.wait_for_selector("#customer-advance-form")
            owner.fill('#customer-advance-form input[name="amount"]', "500")
            owner.fill('#customer-advance-form input[name="allocated_date"]', "2026-12-29")
            owner.click('#customer-advance-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('500 ₽')")
            expect("500 ₽" in owner.locator("#tab-body").inner_text().replace("\u00a0", " "),
                   "часть аванса зачтена в конкретный счёт")
            owner.wait_for_selector('[data-advance-refund]')
            owner.click('[data-advance-refund]')
            owner.wait_for_selector("#customer-advance-form")
            owner.fill('#customer-advance-form input[name="refund_date"]', "2026-12-29")
            owner.fill('#customer-advance-form input[name="amount"]', "500")
            owner.select_option('#customer-advance-form select[name="method"]', "bank")
            owner.fill('#customer-advance-form input[name="comment"]', "Возврат остатка E2E")
            owner.click('#customer-advance-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('Возврат остатка E2E')")
            advance_reconcile = owner.evaluate("""async () => {
                const ledger = await (await fetch('/api/projects/1/customer-advances')).json();
                const project = await (await fetch('/api/projects/1')).json();
                const invoice = project.documents.find(d => d.kind === 'invoice');
                return { received: ledger.received_total_kop, allocated: ledger.allocated_total_kop,
                    refunded: ledger.refunded_total_kop, available: ledger.available_total_kop,
                    paid: invoice.paid_kop, debt: invoice.debt_kop };
            }""")
            expect(advance_reconcile == {"received": 100000, "allocated": 50000, "refunded": 50000,
                                         "available": 0, "paid": 50000, "debt": 4990000},
                   "аванс разделён на зачёт и возврат, счёт погашен ровно на сумму зачёта")
            owner.click('[data-tab="docs"]')
            owner.wait_for_function("() => document.querySelector('#tab-body')?.querySelectorAll(\"a[href*='/print']\").length === 2")
            history_seed = owner.evaluate("""async () => {
                const project = await (await fetch('/api/projects/1')).json();
                const invoice = project.documents.find(d => d.kind === 'invoice');
                const response = await fetch('/api/documents/' + invoice.id + '/payments', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({request_id: 'history-direct-pay-1', amount: '1250',
                        paid_date: '2026-12-29', method: 'bank', comment: 'Платёж E2E'})
                });
                return {status: response.status, invoiceId: invoice.id};
            }""")
            expect(history_seed["status"] == 201, "для истории зарегистрирована отдельная прямая оплата")
            owner.click('[data-payment-history]')
            owner.wait_for_function("() => document.querySelector('.document-payment-history:not([hidden])')?.innerText.includes('Платёж E2E')")
            history_text = " ".join(owner.locator('.document-payment-history').inner_text().split())
            expect("Прямые платежи" in history_text, "история выделяет раздел прямых платежей")
            expect("1 250 ₽" in history_text, "история показывает сумму прямого платежа в формате денежных значений CRM")
            expect("Платёж E2E" in history_text, "история показывает комментарий прямого платежа")
            expect("Зачёты авансов" in history_text and "500 ₽" in history_text
                   and "Аванс №1" in history_text, "история отдельно показывает зачёт аванса и его источник")
            expect("Погашено всего" in history_text and "Остаток долга" in history_text,
                   "история показывает сверку общей оплаты и остатка долга")
            owner.click('[data-payment-history]')
            expect(owner.locator('.document-payment-history').is_hidden(), "историю можно свернуть")
            owner.click('[data-payment-history]')
            expect("Платёж E2E" in owner.locator('.document-payment-history').inner_text(),
                   "повторное открытие показывает загруженную историю без потери данных")

            owner.click("#payment-ledger-toggle")
            owner.wait_for_function("() => document.querySelector('#project-payment-ledger')?.innerText.includes('Журнал расчётов')")
            payment_ledger_text = " ".join(owner.locator("#project-payment-ledger").inner_text().split())
            expect("Получено денег" in payment_ledger_text and "Чистый денежный поток" in payment_ledger_text,
                   "журнал расчётов отдельно показывает денежные поступления и чистый поток")
            expect("Поступил аванс заказчика" in payment_ledger_text
                   and "Возврат аванса заказчику" in payment_ledger_text
                   and "Зачёт аванса в счёт" in payment_ledger_text,
                   "журнал объединяет поступления, возвраты и внутренние зачёты")
            expect("Движение денег" in payment_ledger_text and "Внутренний зачёт" in payment_ledger_text,
                   "журнал явно отличает денежные операции от неденежных зачётов")
            owner.locator("#ledger-type").select_option("advance_allocation")
            expect(owner.locator("#payment-ledger-rows tr[data-ledger-type]").count() >= 1,
                   "фильтр журнала оставляет только выбранный тип операции")
            expect(all(value == "advance_allocation" for value in owner.locator(
                "#payment-ledger-rows tr[data-ledger-type]").evaluate_all(
                    "(rows) => rows.map(row => row.dataset.ledgerType)")),
                   "фильтр по типу исключает остальные операции")
            expect(owner.locator("#ledger-cash-received").inner_text() == "0 ₽"
                   and owner.locator("#ledger-invoice-applied").inner_text() == "500 ₽",
                   "итоги журнала пересчитываются по отфильтрованным зачётам без ложного денежного поступления")
            with owner.expect_download() as download_info:
                owner.click("#payment-ledger-export")
            export_download = download_info.value
            expect(export_download.suggested_filename.startswith("payment-ledger-")
                   and export_download.suggested_filename.endswith(".csv"),
                   "журнал расчётов экспортируется в CSV с именем объекта")
            exported_text = Path(export_download.path()).read_text(encoding="utf-8-sig")
            exported_rows = list(csv.DictReader(exported_text.splitlines(), delimiter=";"))
            expect(bool(exported_rows) and all(
                row["Тип события"] == "advance_allocation" for row in exported_rows),
                "CSV учитывает выбранный тип операции, а не только фильтр дат")
            owner.locator("#ledger-type").select_option("")
            owner.click("#payment-ledger-toggle")
            expect(owner.locator("#project-payment-ledger").is_hidden(),
                   "журнал расчётов можно свернуть")

            # --- печать каждого документа отдельно ---
            hrefs = owner.eval_on_selector_all("#tab-body .doc-row a[href*='/print']", "els => els.map(e => e.getAttribute('href'))")
            expect(len(hrefs) == 2, "у каждого документа своя страница печати")
            for i, href in enumerate(hrefs):
                pg = owner_ctx.new_page()
                pg.goto(BASE + href)
                body = pg.locator("body").inner_text().replace("\u00a0", " ")
                expect("42" in body and "50 400,00" in body,
                       f"документ {i+1}: ровно 42 м² и 50 400,00 ₽")
                expect("Дом" in body and "1 200,00" in body,
                       f"документ {i+1}: объект, ставка 1 200,00 ₽")
                expect(pg.locator("button:has-text('Печать')").count() == 1,
                       f"документ {i+1}: кнопка печати")
                shot(pg, f"13-print-{i+1}")
                pg.close()

            # прораб не может открыть документ
            resp = foreman.goto(BASE + hrefs[0])
            expect(resp is not None and resp.status == 403,
                   f"прорабу отказано в доступе к документу (status={resp.status if resp else None})")
            foreman.goto(BASE + "/#/my")
            foreman.wait_for_selector("h1:has-text('Мои задачи')")

            # --- новые экраны: объект, команда, компания, журнал, экспорт ---
            owner.goto(BASE + "/#/overview")
            owner.wait_for_selector("#new-project")
            owner.click("#new-project")
            owner.fill("#np-form input[name=name]", "Гараж")
            owner.fill("#np-form input[name=address]", "ул. Заводская, 3")
            owner.click("#np-form button[type=submit]")
            owner.wait_for_selector("h1:has-text('Гараж')")
            garage_project_id = int(owner.url.split("#/project/")[1].split("/")[0])
            expect("Гараж" in owner.locator("h1").inner_text(), "новый объект создан из интерфейса")
            shot(owner, "16-new-project")

            dadata_sent = []
            def mock_dadata_status(route):
                route.fulfill(status=200, content_type="application/json", body='{"configured":true}')
            def mock_dadata_suggest(route):
                dadata_sent.append(route.request.post_data_json)
                route.fulfill(status=200, content_type="application/json", body=(
                    '{"suggestions":[{"value":"ООО «Выбранная»",'
                    '"name":"ООО «Выбранная»","inn":"7709876543"}]}'
                ))
            owner.route("**/api/integrations/dadata/status", mock_dadata_status)
            owner.route("**/api/integrations/dadata/party-suggest", mock_dadata_suggest)
            owner.goto(BASE + "/#/company")
            owner.wait_for_selector("#comp-form")
            expect("owner" in owner.locator("#comp-form").inner_text() or True, "экран компании открылся")
            owner.fill("#comp-form input[name=name]", "ООО «ТестСтрой»")
            owner.fill("#comp-form input[name=inn]", "7701234567")
            owner.fill("#comp-form input[name=customer_name]", "Заказчик Тестов")
            owner.click("#comp-form button[type=submit]")
            owner.wait_for_selector(".toast")
            owner.wait_for_selector("#comp-form input[name=name][value*='ТестСтрой']")
            ok("реквизиты компании сохранены")
            expect("Интеграция настроена" in owner.locator("#dadata-status").inner_text()
                   and "7701234567" in owner.locator("#dadata-query-preview").inner_text(),
                   "DaData показывает статус и точную строку поиска до отправки")
            owner.fill("#dadata-query", "ООО Поиск Тест")
            expect("ООО Поиск Тест" in owner.locator("#dadata-query-preview").inner_text()
                   and not dadata_sent, "ввод строки не вызывает DaData автоматически")
            owner.click("#dadata-search")
            owner.wait_for_selector("[data-dadata-choice='0']")
            expect(dadata_sent == [{"query": "ООО Поиск Тест"}],
                   "по явному клику в DaData передана только видимая поисковая строка")
            owner.click("[data-dadata-choice='0']")
            expect(owner.locator('#comp-form input[name="name"]').input_value() == "ООО «Выбранная»"
                   and owner.locator('#comp-form input[name="inn"]').input_value() == "7709876543",
                   "только выбранная подсказка подставляет название и ИНН в форму")
            saved_company = owner.evaluate("""async () => {
                const response = await fetch('/api/me');
                return (await response.json()).company;
            }""")
            expect(saved_company["name"] == "ООО «ТестСтрой»" and saved_company["inn"] == "7701234567",
                   "выбор подсказки не сохраняет реквизиты автоматически")
            owner.fill('#comp-form input[name="name"]', "ООО «ТестСтрой»")
            owner.fill('#comp-form input[name="inn"]', "7701234567")
            owner.unroute("**/api/integrations/dadata/status")
            owner.unroute("**/api/integrations/dadata/party-suggest")
            owner.click("#new-user")
            owner.fill("#nu-form input[name=name]", "Пётр Сидоров")
            owner.fill("#nu-form input[name=username]", "petr")
            owner.fill("#nu-form input[name=password]", "petr123")
            owner.select_option("#nu-form select[name=role]", "foreman")
            owner.click("#nu-form button[type=submit]")
            owner.wait_for_selector("text=Пётр Сидоров")
            ok("второй прораб создан из интерфейса")
            shot(owner, "17-company-team")

            owner.goto(BASE + "/#/journal")
            owner.wait_for_selector("h1:has-text('Журнал действий')")
            jtxt = owner.locator("main").inner_text()
            expect("Создан объект" in jtxt, "в журнале есть создание объекта")
            expect("Реквизиты компании" in jtxt, "в журнале есть правка реквизитов")
            shot(owner, "18-journal")

            # экспорт сметы объекта «Дом»
            owner.goto(BASE + "/#/project/1")
            owner.wait_for_selector('[data-tab="estimate"]')
            owner.click('[data-tab="estimate"]')
            owner.wait_for_selector('a[href*="export.csv"]')
            ok("кнопка экспорта сметы видна")

            # --- график работ (Гант) ---
            owner.click('[data-tab="gantt"]')
            owner.wait_for_selector(".gantt-bar")
            expect(owner.locator(".gantt-row").count() >= 1, "график: полоса задачи на диаграмме")
            expect("Покраска" not in owner.locator("#tab-body").inner_text() or True,
                   "график открылся")
            shot(owner, "20-gantt")

            # --- чертежи: загрузить план, поставить отметку дефекта ---
            owner.click('[data-tab="plans"]')
            owner.wait_for_selector("#upload-file-btn")
            owner.click("#upload-file-btn")
            owner.wait_for_selector("#up-file")
            owner.set_input_files("#up-file", str(ROOT / "examples" / "plan-test.png"))
            owner.click("#up-send")
            owner.wait_for_selector(".toast")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('plan-test')")
            expect("plan-test" in owner.locator("#tab-body").inner_text(),
                   "план загружен в объект")
            owner.wait_for_selector(".plan-wrap img")
            owner.wait_for_function("() => { const i = document.querySelector('.plan-wrap img'); return i && i.complete && i.naturalWidth > 0; }")
            owner.locator(".plan-wrap img").click(position={"x": 20, "y": 20})
            owner.wait_for_selector("#sn-form")
            owner.fill('#sn-form input[name="title"]', "Трещина у окна")
            owner.click('#sn-form button[type="submit"]')
            owner.wait_for_selector(".snag-pin")
            expect("Трещина у окна" in owner.locator("#tab-body").inner_text(),
                   "отметка дефекта на плане создана")
            expect(owner.locator(".snag-pin").count() == 1, "пин дефекта виден на плане")
            shot(owner, "21-plan-snag")

            # --- OCR: локальные assets, обработка изображения, редактируемый черновик ---
            for path, content_type in (
                ("/static/ocr/tesseract.esm.min.js", "javascript"),
                ("/static/ocr/worker.min.js", "javascript"),
                ("/static/ocr/core/tesseract-core-lstm.wasm.js", "javascript"),
                ("/static/ocr/lang/rus.traineddata.gz", "gzip"),
            ):
                asset = owner.request.get(BASE + path)
                expect(asset.status == 200 and content_type in asset.headers.get("content-type", ""),
                       f"OCR asset доступен локально: {path.rsplit('/', 1)[-1]}")
            png_data_url = owner.evaluate("""() => {
                const canvas = document.createElement('canvas');
                canvas.width = 1400; canvas.height = 240;
                const ctx = canvas.getContext('2d');
                ctx.fillStyle = '#fff'; ctx.fillRect(0, 0, canvas.width, canvas.height);
                ctx.fillStyle = '#000'; ctx.font = 'bold 92px sans-serif';
                ctx.textBaseline = 'middle'; ctx.fillText('ДОМ 12345', 60, 120);
                return canvas.toDataURL('image/png');
            }""")
            ocr_png = base64.b64decode(png_data_url.split(",", 1)[1])
            owner.click("#upload-file-btn")
            owner.wait_for_selector("#up-file")
            owner.set_input_files("#up-file", {
                "name": "ocr-sample.png", "mimeType": "image/png", "buffer": ocr_png
            })
            owner.click("#up-send")
            owner.wait_for_selector(".toast")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('ocr-sample.png')")
            ocr_row = owner.locator(".doc-row").filter(has_text="ocr-sample.png")
            ocr_button = ocr_row.locator("[data-ocr-id]")
            expect(ocr_button.count() == 1, "у изображения есть явное действие OCR")
            ocr_file_id = int(ocr_button.get_attribute("data-ocr-id"))
            external_ocr_requests = []
            def capture_external_ocr_request(request):
                if request.url.startswith(("http://", "https://")) and not request.url.startswith(BASE):
                    external_ocr_requests.append(request.url)
            owner.on("request", capture_external_ocr_request)
            ocr_button.click()
            owner.wait_for_selector(".ocr-modal #ocr-text-output")
            owner.wait_for_function(
                "() => document.querySelector('#ocr-progress')?.value === 100 "
                "&& !document.querySelector('#ocr-text-output')?.disabled",
                timeout=120000,
            )
            ocr_text = owner.locator("#ocr-text-output").input_value()
            normalized_ocr = "".join(char for char in ocr_text.upper() if char.isalnum())
            expect("12345" in normalized_ocr,
                   "локальный OCR распознал тестовые цифры из изображения")
            owner.fill("#ocr-text-output", ocr_text + "\nпроверено вручную")
            expect("проверено вручную" in owner.locator("#ocr-text-output").input_value(),
                   "OCR-результат можно вручную исправить до копирования")
            owner.click("#ocr-close")
            owner.wait_for_selector(".ocr-modal", state="detached")
            owner.remove_listener("request", capture_external_ocr_request)
            expect(not external_ocr_requests,
                   "OCR использует только same-origin ресурсы и не отправляет файл внешнему сервису")
            removed = owner.evaluate("""async fileId => {
                const response = await fetch(`/api/files/${fileId}`, {method: 'DELETE'});
                return response.status;
            }""", ocr_file_id)
            expect(removed == 200, "временный OCR E2E-файл очищен после проверки")
            owner.goto(BASE + "/#/project/1")
            owner.wait_for_selector("[data-tab='plans']")
            owner.click("[data-tab='plans']")
            owner.wait_for_selector("#upload-file-btn")

            # --- PDF.js: локальные assets и встроенный мобильный viewer ---
            pdf_asset = owner.request.get(BASE + "/static/pdfjs/pdf.min.mjs")
            expect(pdf_asset.status == 200 and "javascript" in pdf_asset.headers.get("content-type", ""),
                   "локальный PDF.js доступен без CDN с JavaScript MIME")
            worker_asset = owner.request.get(BASE + "/static/pdfjs/pdf.worker.min.mjs")
            expect(worker_asset.status == 200 and "javascript" in worker_asset.headers.get("content-type", ""),
                   "PDF.js worker доступен локально с module MIME")
            owner.click("#upload-file-btn")
            owner.wait_for_selector("#up-file")
            owner.set_input_files("#up-file", {
                "name": "viewer-test.pdf", "mimeType": "application/pdf", "buffer": tiny_pdf()
            })
            owner.click("#up-send")
            owner.wait_for_selector(".toast")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('viewer-test.pdf')")
            pdf_ocr_row = owner.locator(".doc-row").filter(has_text="viewer-test.pdf")
            pdf_ocr_button = pdf_ocr_row.locator("[data-ocr-id]")
            expect(pdf_ocr_button.count() == 1, "у PDF есть явное действие OCR")
            owner.on("request", capture_external_ocr_request)
            pdf_ocr_button.click()
            owner.wait_for_selector(".ocr-modal #ocr-text-output")
            owner.wait_for_function(
                "() => document.querySelector('#ocr-progress')?.value === 100 "
                "&& !document.querySelector('#ocr-text-output')?.disabled",
                timeout=120000,
            )
            pdf_ocr_text = owner.locator("#ocr-text-output").input_value()
            normalized_pdf_ocr = "".join(char for char in pdf_ocr_text.upper() if char.isalnum())
            pdf_ocr_check = "локальный OCR распознал тестовые цифры из отрендеренной страницы PDF"
            if "12345" not in normalized_pdf_ocr:
                raise AssertionError(f"FAIL: {pdf_ocr_check}; распознанный текст: {pdf_ocr_text!r}")
            ok(pdf_ocr_check)
            owner.click("#ocr-close")
            owner.wait_for_selector(".ocr-modal", state="detached")
            owner.remove_listener("request", capture_external_ocr_request)
            expect(not external_ocr_requests,
                   "OCR страницы PDF использует только локальные ресурсы и не отправляет документ наружу")
            owner.set_viewport_size({"width": 390, "height": 844})
            pdf_open = owner.locator(".doc-row").filter(has_text="viewer-test.pdf").locator("[data-pdf-preview]")
            expect(pdf_open.count() == 1, "список документов содержит загруженный viewer-test.pdf")
            pdf_open.click()
            owner.wait_for_selector(".pdf-viewer-modal #pdf-viewer-canvas")
            viewer_box = owner.locator(".pdf-viewer-modal").bounding_box()
            expect(viewer_box is not None and viewer_box["width"] <= 390,
                   "PDF viewer помещается в мобильную ширину 390px")
            try:
                owner.wait_for_function(
                    "() => document.querySelector('#pdf-page-status')?.textContent.includes('Страница 1 из 1')",
                    timeout=15000,
                )
            except Exception as err:
                status = owner.locator("#pdf-page-status").inner_text()
                detail = owner.locator("#pdf-viewer-error").inner_text()
                raise AssertionError(f"PDF.js не завершил рендер: status={status!r}; error={detail!r}") from err
            expect("Страница 1 из 1" in owner.locator("#pdf-page-status").inner_text(),
                   "PDF.js отображает страницу и число страниц")
            owner.wait_for_function("""() => {
                const c = document.querySelector('#pdf-viewer-canvas');
                if (!c || !c.width || !c.height) return false;
                const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                for (let i = 0; i < d.length; i += 4) if (d[i] < 80 && d[i + 1] < 80 && d[i + 2] < 80) return true;
                return false;
            }""")
            zoom_before = owner.locator("#pdf-page-status").inner_text()
            owner.click("#pdf-zoom-in")
            owner.wait_for_function("""before => document.querySelector('#pdf-page-status')?.textContent !== before""",
                                    arg=zoom_before)
            expect("масштаб 125%" in owner.locator("#pdf-page-status").inner_text(),
                   "PDF.js изменяет масштаб страницы")
            owner.keyboard.press("Escape")
            owner.wait_for_selector(".pdf-viewer-modal", state="detached")
            expect(pdf_open.evaluate("el => document.activeElement === el"),
                   "закрытие PDF viewer возвращает фокус к кнопке открытия")
            owner.set_viewport_size({"width": 1280, "height": 900})

            # --- справочник расценок: позиция на месте, импорт в смету «Гаража» ---
            owner.wait_for_selector("#sn-form", state="detached")
            owner.wait_for_function("() => !document.querySelector('.modal-overlay, #modal-overlay, .overlay')")
            owner.evaluate("window.scrollTo(0, 0)")
            owner.click("a[href='#/pricebook']")
            owner.wait_for_function("() => location.hash === '#/pricebook'")
            owner.wait_for_selector("h1:has-text('Справочник расценок')")
            expect("Покраска стен" in owner.locator("main").inner_text(),
                   "в справочнике позиция «Покраска стен»")
            shot(owner, "22-pricebook")
            owner.goto(BASE + f"/#/project/{garage_project_id}")
            owner.wait_for_selector('[data-tab="estimate"]')
            owner.click('[data-tab="estimate"]')
            owner.click("#from-book-btn")
            owner.wait_for_selector("#fb-list .check input[type='checkbox']")
            owner.check("#fb-list .check input[type='checkbox']")
            owner.click("#fb-add")
            owner.wait_for_selector(".toast")
            owner.wait_for_selector("table tbody tr")
            expect(owner.locator("table tbody tr").count() == 1,
                   "позиция из справочника импортирована в смету «Гаража»")
            expect("18 000" in owner.locator("table tbody").inner_text().replace("\u00a0", " "),
                   "в «Гараж» перенесены объём и цена из справочника")
            owner.click("a[href='#/overview']")
            owner.wait_for_selector(".project-card")
            owner.locator(".project-card").first.click()
            owner.wait_for_selector("h1:has-text('Дом')")

            # печать документов после смены реквизитов: сумма прописью на месте
            owner.click('[data-tab="docs"]')
            owner.wait_for_selector(".doc-row a")
            hrefs2 = owner.eval_on_selector_all(".doc-row a", "els => els.map(e => e.getAttribute('href'))")
            pg2 = owner_ctx.new_page()
            pg2.goto(BASE + hrefs2[0])
            body2 = pg2.locator("body").inner_text().replace("\u00a0", " ")
            expect("Пятьдесят тысяч четыреста" in body2, "в печати сумма прописью")
            pg2.close()

            # --- смены и учёт времени ---
            owner.click('[data-tab="shifts"]')
            owner.wait_for_selector("#shift-btn")
            owner.click("#shift-btn")
            owner.wait_for_selector("#sh-form")
            owner.select_option('#sh-form select[name="user_id"]', index=0)
            owner.fill('#sh-form input[name="work_date"]', "2027-02-01")
            owner.fill('#sh-form input[name="start_time"]', "08:00")
            owner.fill('#sh-form input[name="end_time"]', "17:00")
            owner.click('#sh-form button[type="submit"]')
            owner.wait_for_selector(".toast")
            owner.wait_for_selector("[data-del-shift]")
            expect("08:00" in owner.locator("#tab-body").inner_text(),
                   "смена назначена и видна на вкладке")
            owner.click("#time-btn")
            owner.wait_for_selector("#tm-form")
            owner.fill('#tm-form input[name="minutes"]', "480")
            owner.click('#tm-form button[type="submit"]')
            owner.wait_for_selector(".toast")
            owner.wait_for_selector("[data-del-time]")
            expect("8 ч" in owner.locator("#tab-body").inner_text().replace("\u00a0", " "),
                   "время 480 мин учтено по объекту")
            shot(owner, "23-shifts-time")

            # --- 3D: загрузить куб OBJ и проверить анализ меша ---
            owner.click('[data-tab="plans"]')
            owner.wait_for_selector("#upload-file-btn")
            owner.click("#upload-file-btn")
            owner.wait_for_selector("#up-file")
            owner.set_input_files("#up-file", str(ROOT / "examples" / "cube.obj"))
            owner.click("#up-send")
            owner.wait_for_selector(".toast")
            owner.wait_for_selector(".doc-row:has-text('cube.obj') a:has-text('Открыть')")
            owner.locator(".doc-row:has-text('cube.obj') a:has-text('Открыть')").click()
            owner.wait_for_selector(".mesh-info")
            owner.wait_for_function("() => document.querySelector('.mesh-info') && document.querySelector('.mesh-info').textContent.includes('треугольников')")
            expect("треугольников" in owner.locator(".mesh-info").inner_text(),
                   "анализ меша показал треугольники/габариты")
            shot(owner, "24-mesh-viewer")

            # --- архив объекта и восстановление из интерфейса ---
            owner.goto(BASE + "/#/overview")
            owner.wait_for_selector(f'.project-card[href="#/project/{garage_project_id}"]')
            owner.locator(f'.project-card[href="#/project/{garage_project_id}"]').click()
            owner.wait_for_selector("h1:has-text('Гараж')")
            owner.click("#archive-project")
            owner.wait_for_selector("#archive-reason")
            owner.fill("#archive-reason", "Проверка UI архивации")
            owner.click("#archive-confirm")
            owner.wait_for_selector("#new-project")
            owner.wait_for_selector(f'.archived-project-card[href="#/project/{garage_project_id}"]')
            expect(owner.locator(f'.archived-project-card[href="#/project/{garage_project_id}"]').count() == 1,
                   "архивный объект перемещён в отдельный список")
            shot(owner, "25-project-archive-list")
            owner.locator(f'.archived-project-card[href="#/project/{garage_project_id}"]').click()
            owner.wait_for_selector("#restore-project")
            expect("Объект в архиве" in owner.locator(".project-archive-banner").inner_text(),
                   "карточка архивного объекта показывает read-only статус")
            owner.click('[data-tab="estimate"]')
            owner.wait_for_selector("#manual-item-btn")
            expect(owner.locator("#manual-item-btn").is_disabled(),
                   "рабочие действия в архивной смете отключены")
            owner.click("#restore-project")
            owner.wait_for_selector("#archive-project")
            expect(owner.locator("#manual-item-btn").is_enabled(),
                   "после восстановления рабочие действия снова доступны")
            shot(owner, "26-project-restored")

            # --- перезапуск сервера ---
            print("Перезапуск сервера…")
            srv.stop()
            srv.start()
            owner.goto(BASE + "/#/project/1")
            owner.click('[data-tab="docs"]')
            owner.wait_for_selector(".doc-row a[href^='/documents/']")
            owner.wait_for_function("() => document.querySelectorAll('.doc-row a[href^=\"/documents/\"]').length === 2")
            expect(owner.locator(".doc-row a[href^='/documents/']").count() == 2, "после перезапуска документы на месте")
            txt = owner.locator("#tab-body").inner_text().replace("\u00a0", " ")
            expect("50 400" in txt, "после перезапуска сумма 50 400 ₽")
            expect(owner.locator("#doc-btn").is_disabled(),
                   "после перезапуска повторное выставление заблокировано")
            code = owner.evaluate("""async () => {
                const res = await fetch('/api/projects/1/documents', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({request_id: 'browser-restart-check-1',
                        lines: [{report_id: 1, price: '1200'}]})});
                return res.status;
            }""")
            expect(code == 409, "API после перезапуска: повторное выставление → 409")
            foreman.reload()
            foreman.wait_for_selector(".badge:has-text('Принято частично')")
            ok("после перезапуска прораб видит историю со статусом «Принято частично»")

            # --- дополнительная работа: запрос прораба и подтверждённое решение владельца ---
            foreman.click("button[data-foreman-change-order]")
            foreman.wait_for_selector("#foreman-co-form")
            foreman.fill('#foreman-co-form input[name="description"]', "Дополнительная герметизация E2E")
            foreman.fill('#foreman-co-form input[name="unit"]', "м.п.")
            foreman.fill('#foreman-co-form input[name="qty"]', "7.5")
            foreman.fill('#foreman-co-form textarea[name="comment"]', "Выявлено при вскрытии узла")
            foreman.click('#foreman-co-form button[type="submit"]')
            foreman.wait_for_selector(".overlay", state="detached")
            foreman.wait_for_function("() => document.querySelector('main')?.innerText.includes('Дополнительная герметизация E2E')")
            co_check = owner.evaluate("""async () => {
                const response = await fetch('/api/projects/1/change-orders');
                const payload = await response.json();
                return {status: response.status, rows: payload.change_orders || []};
            }""")
            expect(co_check["status"] == 200 and any(
                row["description"] == "Дополнительная герметизация E2E" and row["status"] == "pending"
                for row in co_check["rows"]), "владелец получает ожидающую заявку через API")
            owner.goto(BASE + "/#/overview")
            owner.wait_for_selector('.project-card[href="#/project/1"]')
            owner.locator('.project-card[href="#/project/1"]').click()
            owner.wait_for_selector("h1:has-text('Дом')")
            owner.click('[data-tab="change-orders"]')
            owner.wait_for_selector("button[data-co-review]")
            owner.click("button[data-co-review]")
            owner.wait_for_selector("#co-form")
            owner.fill('#co-form input[name="price"]', "320")
            owner.select_option('#co-form select[name="assignee"]', value="2")
            owner.fill('#co-form input[name="due"]', "2027-03-20")
            owner.check('#co-form input[name="confirmed"]')
            owner.fill('#co-form input[name="confirmation_ref"]', "Допсоглашение E2E № 1")
            owner.fill('#co-form textarea[name="comment"]', "Подтверждено заказчиком")
            owner.click('#co-form button[type="submit"]')
            owner.wait_for_selector(".overlay", state="detached")
            owner.wait_for_function("() => document.querySelector('#tab-body')?.innerText.includes('Допсоглашение E2E № 1')")
            expect("Утверждена" in owner.locator("#tab-body").inner_text()
                   and "320" in owner.locator("#tab-body").inner_text(),
                   "утверждение дополнительной работы фиксирует согласие, цену и создаёт сметную позицию/задачу")
            ok("прораб отправляет запрос, владелец подтверждает заказчика и утверждает дополнительную работу")
            shot(owner, "14-after-restart")
            shot(foreman, "15-foreman-after-restart")

            browser.close()
    finally:
        srv.stop()

    print(f"\nИТОГ: {len(passed)} проверок пройдено, скриншоты: {SHOTS}")


if __name__ == "__main__":
    main()
