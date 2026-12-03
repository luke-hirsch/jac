from django.db import migrations, models

# The opening rule as spa.0009 left it, and as it reads since: motivation plus a short profile,
# because a story opening read like a blog post (2026-12-03). Spelled out, like spa.0009 does.
OLD_OPENING_RULE = (
    "Open with something concrete from the candidate, usually from their work: an experience, "
    "a moment or a genuine motivation, told plainly, and only then the link to the "
    "organisation. Never a thesis that restates the posting's requirements, and never a "
    "paraphrase of the posting or the company "
    "(DE: 'Sie suchen …', 'Ihr Unternehmen …', 'Mit großem Interesse …'; "
    "EN: 'You are looking for …')."
)
NEW_OPENING_RULE = (
    "Open with the candidate's motivation and a short profile, plainly and classically: why "
    "they want this kind of work, then who they are professionally and three concrete things "
    "they have done. No scene or story unless the user asks for one. Never a thesis that "
    "restates the posting's requirements, and never a paraphrase of the posting or the company "
    "(DE: 'Sie suchen …', 'Ihr Unternehmen …', 'Mit großem Interesse …'; "
    "EN: 'You are looking for …')."
)
MAX_STYLE_RULES_LEN = 2000


def _swap(apps, old, new):
    """`old` becomes `new` in every account that has it word for word, where it still fits.
    A rule the user changed is theirs."""
    Profile = apps.get_model("spa", "PersonalityProfile")
    for profile in Profile.objects.filter(style_rules__contains=old).only(
        "pk", "style_rules"
    ):
        rules = profile.style_rules.replace(old, new)
        if len(rules) <= MAX_STYLE_RULES_LEN:
            Profile.objects.filter(pk=profile.pk).update(style_rules=rules)


def new_opening_rule(apps, schema_editor):
    _swap(apps, OLD_OPENING_RULE, NEW_OPENING_RULE)


def old_opening_rule(apps, schema_editor):
    _swap(apps, NEW_OPENING_RULE, OLD_OPENING_RULE)


class Migration(migrations.Migration):
    dependencies = [
        ("spa", "0009_dossier_basis"),
    ]

    operations = [
        migrations.AlterField(
            model_name="personalityprofile",
            name="style_rules",
            field=models.TextField(
                blank=True,
                db_default="No em or en dashes as punctuation. Use commas, colons, full stops or parentheses.\nNo 'not X but Y' antithesis constructions (DE: 'nicht nur … sondern', 'kein … sondern'), and no other recognisable AI writing tics.\nOpen with the candidate's motivation and a short profile, plainly and classically: why they want this kind of work, then who they are professionally and three concrete things they have done. No scene or story unless the user asks for one. Never a thesis that restates the posting's requirements, and never a paraphrase of the posting or the company (DE: 'Sie suchen …', 'Ihr Unternehmen …', 'Mit großem Interesse …'; EN: 'You are looking for …').\nLet the evidence speak: no sentence that tells the reader the candidate matches the role (DE: 'Genau diese Mischung beschreibt eure Stelle', 'Das ist genau das, was ihr sucht'; EN: 'That's exactly what you're looking for').",
                default="No em or en dashes as punctuation. Use commas, colons, full stops or parentheses.\nNo 'not X but Y' antithesis constructions (DE: 'nicht nur … sondern', 'kein … sondern'), and no other recognisable AI writing tics.\nOpen with the candidate's motivation and a short profile, plainly and classically: why they want this kind of work, then who they are professionally and three concrete things they have done. No scene or story unless the user asks for one. Never a thesis that restates the posting's requirements, and never a paraphrase of the posting or the company (DE: 'Sie suchen …', 'Ihr Unternehmen …', 'Mit großem Interesse …'; EN: 'You are looking for …').\nLet the evidence speak: no sentence that tells the reader the candidate matches the role (DE: 'Genau diese Mischung beschreibt eure Stelle', 'Das ist genau das, was ihr sucht'; EN: 'That's exactly what you're looking for').",
                max_length=2000,
            ),
        ),
        migrations.RunPython(new_opening_rule, old_opening_rule),
    ]
