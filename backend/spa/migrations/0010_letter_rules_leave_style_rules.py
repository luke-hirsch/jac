from django.db import migrations, models

# jac's opening and fit rules leave the accounts' style rules (2026-12-03). They're jac's letter
# rules, stated in rules/applications.md and in the writer's prompt; in the style rules they
# read as the user's own word, which Claude may break only after the user's yes. Removed where
# an account still has one word for word, as a line of its own: a rule the user changed is
# theirs and stays. Spelled out, like spa.0006 and spa.0009 do.
STORY_OPENING_RULE = (  # spa.0006's, still there where spa.0009 had no room to swap it
    "Open with the candidate's own story: a concrete experience, moment or genuine motivation, "
    "told plainly, and only then the link to the organisation. Never a thesis that restates "
    "the posting's requirements, and never a paraphrase of the posting or the company "
    "(DE: 'Sie suchen …', 'Ihr Unternehmen …', 'Mit großem Interesse …'; "
    "EN: 'You are looking for …')."
)
OPENING_RULE = (  # spa.0009's
    "Open with something concrete from the candidate, usually from their work: an experience, "
    "a moment or a genuine motivation, told plainly, and only then the link to the "
    "organisation. Never a thesis that restates the posting's requirements, and never a "
    "paraphrase of the posting or the company "
    "(DE: 'Sie suchen …', 'Ihr Unternehmen …', 'Mit großem Interesse …'; "
    "EN: 'You are looking for …')."
)
FIT_RULE = (
    "Let the evidence speak: no sentence that tells the reader the candidate matches the role "
    "(DE: 'Genau diese Mischung beschreibt eure Stelle', 'Das ist genau das, was ihr sucht'; "
    "EN: 'That's exactly what you're looking for')."
)
RULES = (STORY_OPENING_RULE, OPENING_RULE, FIT_RULE)


def remove_rules(apps, schema_editor):
    Profile = apps.get_model("spa", "PersonalityProfile")
    for profile in Profile.objects.only("pk", "style_rules"):
        lines = profile.style_rules.splitlines()
        kept = [line for line in lines if line.strip() not in RULES]
        if kept != lines:
            Profile.objects.filter(pk=profile.pk).update(style_rules="\n".join(kept))


class Migration(migrations.Migration):
    # Backwards it leaves the rules out: it can't tell who had them, and the code before it
    # doesn't need them (its rules file and prompt carry the opening and the fit as well).

    dependencies = [
        ("spa", "0009_dossier_basis"),
    ]

    operations = [
        migrations.AlterField(
            model_name="personalityprofile",
            name="style_rules",
            field=models.TextField(
                blank=True,
                db_default="No em or en dashes as punctuation. Use commas, colons, full stops or parentheses.\nNo 'not X but Y' antithesis constructions (DE: 'nicht nur … sondern', 'kein … sondern'), and no other recognisable AI writing tics.",
                default="No em or en dashes as punctuation. Use commas, colons, full stops or parentheses.\nNo 'not X but Y' antithesis constructions (DE: 'nicht nur … sondern', 'kein … sondern'), and no other recognisable AI writing tics.",
                max_length=2000,
            ),
        ),
        migrations.RunPython(remove_rules, migrations.RunPython.noop),
    ]
