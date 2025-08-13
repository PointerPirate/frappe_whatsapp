# Copyright (c) 2022, Shridhar Patil and contributors
# For license information, please see license.txt
import json
import traceback

import frappe
from frappe.model.document import Document
from frappe.integrations.utils import make_post_request


class WhatsAppMessage(Document):
    """Send whats app messages."""

    def before_insert(self):
        """Send message before insert."""
        if self.type == "Outgoing" and self.message_type != "Template":
            # Build payload
            if self.attach and not self.attach.startswith("http"):
                link = frappe.utils.get_url() + "/" + self.attach
            else:
                link = self.attach

            data = {
                "messaging_product": "whatsapp",
                "to": self.format_number(self.to),
                "type": self.content_type,
            }

            if self.is_reply and self.reply_to_message_id:
                data["context"] = {"message_id": self.reply_to_message_id}

            if self.content_type in ["document", "image", "video"]:
                data[self.content_type.lower()] = {
                    "link": link,
                    "caption": self.message,
                }
            elif self.content_type == "reaction":
                data["reaction"] = {
                    "message_id": self.reply_to_message_id,
                    "emoji": self.message,
                }
            elif self.content_type == "text":
                data["text"] = {"preview_url": True, "body": self.message}
            elif self.content_type == "audio":
                # (Kept your intent; WA expects {"audio": {"link": ...}})
                data["audio"] = {"link": link}

            try:
                self.notify(data)
                self.status = "Success"
            except Exception as e:
                err = self._format_exception(e)
                self.status = f"Failed: {err}"
                frappe.throw(f"Failed to send message:\n{err}")

        elif (
            self.type == "Outgoing"
            and self.message_type == "Template"
            and not self.message_id
        ):
            try:
                self.send_template()
                self.status = "Success"
            except Exception as e:
                err = self._format_exception(e)
                self.status = f"Failed: {err}"
                frappe.throw(f"Failed to send template:\n{err}")

    def send_template(self):
        """Send template."""
        template = frappe.get_doc("WhatsApp Templates", self.template)
        data = {
            "messaging_product": "whatsapp",
            "to": self.format_number(self.to),
            "type": "template",
            "template": {
                "name": template.actual_name or template.template_name,
                "language": {"code": template.language_code},
                "components": [],
            },
        }

        if template.sample_values:
            field_names = (
                template.field_names.split(",")
                if template.field_names
                else template.sample_values.split(",")
            )

            parameters = []
            template_parameters = []

            if getattr(self.flags, "custom_ref_doc", None):
                custom_values = self.flags.custom_ref_doc
                for field_name in field_names:
                    value = custom_values.get(field_name.strip())
                    parameters.append({"type": "text", "text": value})
                    template_parameters.append(value)
            else:
                ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)
                for field_name in field_names:
                    value = ref_doc.get_formatted(field_name.strip())
                    parameters.append({"type": "text", "text": value})
                    template_parameters.append(value)

            self.template_parameters = json.dumps(template_parameters)

            data["template"]["components"].append(
                {
                    "type": "body",
                    "parameters": parameters,
                }
            )

        # Optional header (image)
        if getattr(template, "header_type", None) and getattr(template, "sample", None):
            if template.header_type == "IMAGE":
                if template.sample.startswith("http"):
                    url = f"{template.sample}"
                else:
                    url = f"{frappe.utils.get_url()}{template.sample}"
                data["template"]["components"].append(
                    {
                        "type": "header",
                        "parameters": [
                            {
                                "type": "image",
                                "image": {"link": url},
                            }
                        ],
                    }
                )

        # Actually send
        self.notify(data)

    def notify(self, data):
        """Call WA API and capture full errors."""
        settings = frappe.get_doc("WhatsApp Settings", "WhatsApp Settings")
        token = settings.get_password("token")

        headers = {
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
        }

        url = f"{settings.url}/{settings.version}/{settings.phone_id}/messages"

        try:
            response = make_post_request(
                url,
                headers=headers,
                data=json.dumps(data),
            )
            self.message_id = response["messages"][0]["id"]

        except Exception as e:
            # Try to extract as much detail as possible from the integration request
            error_payload = {}
            http_status = None
            try:
                if hasattr(frappe.flags, "integration_request") and frappe.flags.integration_request:
                    ir = frappe.flags.integration_request
                    # Frappe stores request/response here for make_post_request
                    http_status = getattr(ir, "status_code", None) or getattr(ir, "status", None)
                    try:
                        error_payload = ir.json()
                    except Exception:
                        try:
                            error_payload = {"raw": ir.get("data") if isinstance(ir, dict) else str(ir)}
                        except Exception:
                            error_payload = {}
            except Exception:
                # ignore secondary extraction errors
                pass

            # Build a readable error message
            err_lines = ["WhatsApp API Error"]
            if http_status:
                err_lines.append(f"HTTP Status: {http_status}")
            if error_payload:
                try:
                    # Prefer `error` object if present (Facebook-style)
                    fb_err = error_payload.get("error")
                    if fb_err:
                        err_lines.append("API Error JSON:")
                        err_lines.append(json.dumps(fb_err, indent=2, ensure_ascii=False))
                    else:
                        err_lines.append("API Response JSON:")
                        err_lines.append(json.dumps(error_payload, indent=2, ensure_ascii=False))
                except Exception:
                    err_lines.append(f"API Raw: {str(error_payload)}")

            # Always include Python exception string
            err_lines.append(f"Exception: {str(e)}")

            full_error = "\n".join(err_lines)

            # Log a doc with the raw payload if available
            try:
                meta = (
                    frappe.flags.integration_request.json()
                    if hasattr(frappe.flags, "integration_request") and frappe.flags.integration_request
                    else {}
                )
                frappe.get_doc(
                    {
                        "doctype": "WhatsApp Notification Log",
                        "template": data.get("type", "Text Message"),
                        "meta_data": meta,
                    }
                ).insert(ignore_permissions=True)
            except Exception:
                # Swallow logging errors; don't mask the primary error
                pass

            # Set status and raise with detailed info
            self.status = f"Failed: {full_error}"
            frappe.throw(msg=full_error, title="WhatsApp API Error")

    def format_number(self, number: str) -> str:
        """Normalize + prefixed numbers to plain E.164 digits for WA Cloud."""
        if number and number.startswith("+"):
            number = number[1:]
        return number


def on_doctype_update():
    frappe.db.add_index("WhatsApp Message", ["reference_doctype", "reference_name"])


@frappe.whitelist()
def send_template(to, reference_doctype, reference_name, template):
    """Server method to trigger a template send and surface full errors to caller."""
    try:
        doc = frappe.get_doc(
            {
                "doctype": "WhatsApp Message",
                "to": to,
                "type": "Outgoing",
                "message_type": "Template",
                "reference_doctype": reference_doctype,
                "reference_name": reference_name,
                "content_type": "text",
                "template": template,
            }
        )
        doc.save()
        return {"status": doc.status or "Queued", "message_id": getattr(doc, "message_id", None)}
    except Exception as e:
        # Mirror the same detailed error style here
        tb = traceback.format_exc()
        frappe.log_error(tb, "WhatsApp send_template error")
        # Try to surface integration payload if present
        meta = {}
        if hasattr(frappe.flags, "integration_request") and frappe.flags.integration_request:
            try:
                meta = frappe.flags.integration_request.json()
            except Exception:
                meta = {}
        err = {
            "error": str(e),
            "traceback": tb.splitlines()[-5:],  # last few lines for brevity
            "integration_meta": meta,
        }
        # Raise a richly detailed error
        frappe.throw(json.dumps(err, indent=2, ensure_ascii=False), title="WhatsApp Template Send Error")
