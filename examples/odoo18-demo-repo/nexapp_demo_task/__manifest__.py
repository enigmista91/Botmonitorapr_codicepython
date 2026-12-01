{
    "name": "Nexapp Demo Task",
    "version": "18.0.1.0.0",
    "category": "Productivity",
    "summary": "Modulo dimostrativo Odoo 18.0 per testare Odoo PR Bot e Runbot",
    "author": "Nexapp",
    "website": "https://github.com/enigmista91/Botmonitorapr_codicepython",
    "license": "LGPL-3",
    "depends": ["base", "mail"],
    "maintainers": ["enigmista91"],
    "data": [
        "security/ir.model.access.csv",
        "views/demo_task_views.xml",
    ],
    "demo": [
        "data/demo_task_demo.xml",
    ],
    "application": True,
    "installable": True,
}
