"""Exercise the occurrence forms through the real browser and OIDC provider."""

from fastapi import FastAPI
from httpx import AsyncClient

from fulfillflow.access.browser import logged_in_page
from tests.access_support import authenticated_client
from tests.ui.support import confirm_order, create_order, create_shipment


async def test_occurrence_journey_preserves_shipment_and_history(
    ui_application: FastAPI, ui_client: AsyncClient
) -> None:
    order = await create_order(ui_client, reference="UI-OCCURRENCE")
    await confirm_order(ui_client, order["id"])
    shipment = await create_shipment(ui_client, order["id"], tracking_code="UIOCCURRENCE")
    shipment_path = "/shipments/" + shipment["id"]
    reason = "Confirmar endereço"
    note = "Endereço confirmado com o destinatário"
    justification = "Contato concluído"

    def exercise(origin: str, username: str, password: str) -> None:
        with logged_in_page(origin, username, password) as (page, status):
            assert status == 200
            if username == "operator":
                page.goto(origin + shipment_path)
                page.get_by_role("link", name="Abrir ocorrência").click()
                assert page.get_by_label("ID da remessa").input_value() == shipment["id"]
                page.get_by_label("Motivo").fill(reason)
                page.get_by_role("button", name="Abrir ocorrência").click()
                page.get_by_role("heading", name=reason).wait_for()
                page.get_by_role("button", name="Assumir atendimento").click()
                assert page.get_by_text("Atendimento assumido.", exact=True).is_visible()
                page.get_by_label("Providência").fill(note)
                page.get_by_label("Justificativa").fill(justification)

                warnings = []

                def keep_draft(dialog):
                    warnings.append(dialog.message)
                    dialog.dismiss()

                page.once("dialog", keep_draft)
                page.get_by_role("button", name="Encerrar ocorrência").click()
                assert len(warnings) == 1
                assert "providência não salva" in warnings[0]
                assert page.get_by_label("Providência").input_value() == note
                assert page.get_by_label("Justificativa").input_value() == justification
                assert page.get_by_text("Em atendimento", exact=True).is_visible()
                assert not page.get_by_text(note, exact=True).is_visible()

                page.get_by_role("button", name="Registrar providência").click()
                assert page.get_by_text("Providência registrada.", exact=True).is_visible()
                page.get_by_label("Justificativa").fill(justification)
                page.get_by_role("button", name="Encerrar ocorrência").click()
                assert page.get_by_text("Ocorrência encerrada.", exact=True).is_visible()
            else:
                page.goto(origin + shipment_path)
                page.get_by_role("link", name="Ver ocorrências").click()
                page.get_by_label("Estado").select_option("CLOSED")
                page.get_by_role("button", name="Filtrar").click()
                page.get_by_role("link", name=reason).click()
                assert page.locator("main form[method=post]").count() == 0
            page.get_by_role("heading", name="Histórico do atendimento").wait_for()
            assert page.get_by_text(note, exact=True).is_visible()
            assert page.get_by_text(justification, exact=True).is_visible()
            assert page.get_by_text("Encerrada", exact=True).is_visible()
            assert page.get_by_text("Synthetic operator", exact=True).first.is_visible()
            response = page.context.request.get(origin + "/api/v1" + shipment_path)
            assert response.json()["status"] == shipment["status"]
            response = page.context.request.get(origin + "/api/v1/orders/" + order["id"])
            assert response.json()["status"] == "CONFIRMED"

    for role in ("operator", "viewer"):
        await authenticated_client(ui_client, ui_application, username=role, journey=exercise)

    def close_without_note(origin: str, username: str, password: str) -> None:
        with logged_in_page(origin, username, password) as (page, status):
            assert status == 200
            page.goto(origin + shipment_path)
            page.get_by_role("link", name="Abrir ocorrência").click()
            page.get_by_label("Motivo").fill("Ocorrência em duplicidade")
            page.get_by_role("button", name="Abrir ocorrência").click()
            page.get_by_role("button", name="Assumir atendimento").click()
            page.get_by_label("Providência").fill("Rascunho a descartar")
            page.get_by_label("Justificativa").fill("Caso duplicado")
            page.once("dialog", lambda dialog: dialog.accept())
            page.get_by_role("button", name="Encerrar ocorrência").click()
            assert page.get_by_text("Ocorrência encerrada.", exact=True).is_visible()
            assert page.get_by_text("Encerrada", exact=True).is_visible()
            assert page.get_by_text("Caso duplicado", exact=True).is_visible()
            assert not page.get_by_text("Rascunho a descartar", exact=True).is_visible()

    await authenticated_client(ui_client, ui_application, journey=close_without_note)
