from odoo import api, fields, models


class NexappDemoTask(models.Model):
    _name = "nexapp.demo.task"
    _description = "Nexapp Demo Task"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "priority desc, id desc"

    name = fields.Char(string="Titolo", required=True, tracking=True)
    code = fields.Char(string="Codice", default="TASK-001", copy=False, tracking=True)
    description = fields.Text(string="Descrizione")
    user_id = fields.Many2one(
        comodel_name="res.users",
        string="Assegnato a",
        default=lambda self: self.env.user,
        tracking=True,
    )
    priority = fields.Selection(
        selection=[("0", "Normale"), ("1", "Alta")],
        string="Priorità",
        default="0",
    )
    state = fields.Selection(
        selection=[
            ("draft", "Bozza"),
            ("in_progress", "In Corso"),
            ("done", "Completato"),
        ],
        string="Stato",
        default="draft",
        tracking=True,
    )
    active = fields.Boolean(default=True)

    @api.depends("code", "name")
    def _compute_display_name(self):
        for record in self:
            if record.code:
                record.display_name = f"[{record.code}] {record.name or ''}"
            else:
                record.display_name = record.name or ""

    def action_start(self):
        self.write({"state": "in_progress"})

    def action_done(self):
        self.write({"state": "done"})

    def action_reset_draft(self):
        self.write({"state": "draft"})
