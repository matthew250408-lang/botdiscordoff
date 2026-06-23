"""
Cog : commandes Discord autour des codes Premium.

- /code premium                 → user voit les codes qui lui sont destinés
- /code utiliser code:... serveur:...  → applique un code sur un serveur dont
                                          il est admin
- /premium-admin generate-code … → owner crée un code pour un destinataire

Les paiements Stripe et PayPal sont actifs (mode live).
Les codes sont réservés aux essais, cadeaux et compensations émis par l'équipe.
Le tunnel d'achat principal passe par le dashboard : /premium
"""
from __future__ import annotations

from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from utils.premium import (
    OWNER_IDS, TIER_LABELS,
    TIER_PREMIUM, TIER_PREMIUM_PLUS,
)
from utils.premium_codes import (
    generate_code, list_codes_for_user, redeem_code,
)


def _fmt_duration(days: int | None) -> str:
    if days is None or days <= 0:
        return "à vie"
    if days % 365 == 0:
        n = days // 365
        return f"{n} an" + ("s" if n > 1 else "")
    if days % 30 == 0:
        n = days // 30
        return f"{n} mois"
    return f"{days} jour" + ("s" if days > 1 else "")


def _fmt_dt(dt: datetime | None) -> str:
    if not dt:
        return "—"
    return discord.utils.format_dt(dt, style="R")


class TierChoice(app_commands.Choice):
    pass


TIER_CHOICES = [
    app_commands.Choice(name="💎 Premium", value=TIER_PREMIUM),
    app_commands.Choice(name="👑 Premium+", value=TIER_PREMIUM_PLUS),
]

DURATION_CHOICES = [
    app_commands.Choice(name="7 jours (essai)", value=7),
    app_commands.Choice(name="30 jours (1 mois)", value=30),
    app_commands.Choice(name="90 jours (3 mois)", value=90),
    app_commands.Choice(name="365 jours (1 an)", value=365),
    app_commands.Choice(name="À vie (lifetime)", value=0),
]


class PremiumCodesCog(commands.Cog):
    """Commandes /code (user) et /premium-admin generate-code (owner)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # NB : la table `premium_codes` est initialisée de façon paresseuse
        # au premier appel à generate_code/list_codes_for_user/redeem_code.
        # On évite l'init synchrone ici pour ne pas bloquer le boot du bot
        # si la base PostgreSQL est lente à répondre.

    # ----------------------------- /code (user) -----------------------------

    code_group = app_commands.Group(
        name="code",
        description="Gérer tes codes Premium personnels",
    )

    @code_group.command(
        name="premium",
        description="Affiche les codes Premium qui te sont destinés",
    )
    async def code_premium(self, interaction: discord.Interaction):
        """Liste les codes Premium offerts à l'utilisateur (privé)."""
        codes = list_codes_for_user(interaction.user.id)

        if not codes:
         embed = discord.Embed(
            title="🎟️ Tes codes Premium",
            description=(
                f"Tu as **{len(codes)} code(s) en attente**. Pour les utiliser :\n"
                "→ Choisis un serveur dont tu es **administrateur**\n"
                "→ Lance `/code utiliser code:… serveur:…`\n\n"
                "Les codes sont **privés** : ne les partage pas si tu veux les "
                "garder pour tes propres serveurs."
            ),
            color=0xa855f7,
            timestamp=datetime.now(timezone.utc),
        )
        for c in codes[:10]:
            tier_label = TIER_LABELS.get(c["tier"], c["tier"])
            duration = _fmt_duration(c.get("duration_days"))
            value_lines = [
                f"`{c['code']}`",
                f"**Tier** : {tier_label} • **Durée** : {duration}",
            ]
            if c.get("expires_at"):
                value_lines.append(f"⏳ Valable {_fmt_dt(c['expires_at'])}")
            if c.get("note"):
                value_lines.append(f"📝 *{c['note']}*")
            embed.add_field(
                name=f"{tier_label} — {duration}",
                value="\n".join(value_lines),
                inline=False,
            )
        if len(codes) > 10:
            embed.set_footer(text=f"+ {len(codes) - 10} autre(s) code(s) non affiché(s)")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @code_group.command(
        name="utiliser",
        description="Appliquer un code Premium à un de tes serveurs",
    )
    @app_commands.describe(
        code="Le code reçu (format : MIA-XXXX-YYYY-ZZZZ)",
        serveur_id="ID du serveur cible (clic droit serveur → Copier l'ID en mode dev)",
    )
    async def code_utiliser(
        self,
        interaction: discord.Interaction,
        code: str,
        serveur_id: str,
    ):
        try:
            target_guild_id = int(serveur_id.strip())
        except ValueError:
            await interaction.response.send_message(
                "❌ L'ID du serveur doit être un nombre. Active le mode développeur "
                "Discord (Paramètres → Avancés), puis clic droit sur le serveur → "
                "« Copier l'ID ».",
                ephemeral=True,
            )
            return

        # Vérifier que l'utilisateur a la permission « Gérer le serveur » sur la cible
        target_guild = self.bot.get_guild(target_guild_id)
        if target_guild is None:
            await interaction.response.send_message(
                f"❌ Le bot n'est pas présent sur le serveur `{target_guild_id}`. "
                "Invite-le d'abord avant d'appliquer ton code.",
                ephemeral=True,
            )
            return

        member = target_guild.get_member(interaction.user.id)
        if member is None:
            try:
                member = await target_guild.fetch_member(interaction.user.id)
            except discord.HTTPException:
                member = None
        if member is None or not member.guild_permissions.manage_guild:
            await interaction.response.send_message(
                f"❌ Tu dois avoir la permission **« Gérer le serveur »** sur "
                f"**{target_guild.name}** pour appliquer un code Premium.",
                ephemeral=True,
            )
            return

        result = redeem_code(code, interaction.user.id, target_guild_id)
        if not result["ok"]:
            messages = {
                "not_found":           "❌ Code introuvable. Vérifie l'orthographe (le format est `MIA-XXXX-YYYY-ZZZZ`).",
                "already_redeemed":    "❌ Ce code a **déjà été utilisé**.",
                "expired":             "❌ Ce code est **expiré**.",
                "wrong_recipient":     "❌ Ce code est destiné à **un autre utilisateur**.",
                "service_unavailable": "❌ Service temporairement indisponible. Réessaie dans quelques minutes.",
                "internal_error":      "❌ Erreur interne. Contacte le support si le problème persiste.",
            }
            await interaction.response.send_message(
                messages.get(result["reason"], "❌ Échec de l'application du code."),
                ephemeral=True,
            )
            return

        tier_label = TIER_LABELS.get(result["tier"], result["tier"])
        expires = result.get("expires")
        when = f"jusqu'au {_fmt_dt(expires)}" if expires else "**à vie**"
        embed = discord.Embed(
            title="🎉 Code appliqué !",
            description=(
                f"**{target_guild.name}** est maintenant **{tier_label}** {when}.\n\n"
                "Tu reçois automatiquement le rôle correspondant dans le serveur "
                "de support Miaouscle si tu en es membre."
            ),
            color=0x10b981,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="Merci de soutenir Miaouscle 💜")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # ---------------------- /premium-admin generate-code (owner) ----------------------

    premium_admin_group = app_commands.Group(
        name="premium-admin-codes",
        description="Génération de codes Premium (réservée aux owners)",
    )

    @premium_admin_group.command(
        name="generer",
        description="Génère un code Premium et l'attribue à un utilisateur",
    )
    @app_commands.describe(
        tier="Niveau Premium offert par ce code",
        duree="Durée du Premium accordé (à vie = lifetime)",
        destinataire="L'utilisateur qui verra le code via /code premium",
        valable_jours="Combien de jours le code reste valable sans utilisation (défaut : 90)",
        note="Note interne (raison, occasion…)",
    )
    @app_commands.choices(tier=TIER_CHOICES, duree=DURATION_CHOICES)
    async def generer(
        self,
        interaction: discord.Interaction,
        tier: app_commands.Choice[str],
        duree: app_commands.Choice[int],
        destinataire: discord.User,
        valable_jours: int = 90,
        note: str = "",
    ):
        if interaction.user.id not in OWNER_IDS:
            await interaction.response.send_message(
                "❌ Réservé aux propriétaires du bot.", ephemeral=True
            )
            return

        duration_days = duree.value if duree.value > 0 else None
        code = generate_code(
            tier=tier.value,
            duration_days=duration_days,
            created_by=interaction.user.id,
            recipient_user_id=destinataire.id,
            expires_in_days=valable_jours if valable_jours > 0 else None,
            note=note or None,
        )
        if not code:
            await interaction.response.send_message(
                "❌ Impossible de générer un code (DB indisponible ?).", ephemeral=True
            )
            return

        tier_label = TIER_LABELS.get(tier.value, tier.value)
        duration_label = _fmt_duration(duration_days)
        embed = discord.Embed(
            title="✅ Code Premium généré",
            description=(
                f"**Code** : `{code}`\n"
                f"**Tier** : {tier_label}\n"
                f"**Durée Premium** : {duration_label}\n"
                f"**Destinataire** : {destinataire.mention}\n"
                f"**Validité du code** : {valable_jours} jour(s)\n"
                + (f"**Note** : {note}\n" if note else "")
                + "\nLe destinataire peut désormais le voir via `/code premium`."
            ),
            color=0x10b981,
            timestamp=datetime.now(timezone.utc),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

        # DM optionnel au destinataire
        try:
            dm_embed = discord.Embed(
                title="🎁 Tu as reçu un code Premium Miaouscle !",
                description=(
                    f"**Code** : `{code}`\n"
                    f"**Tier** : {tier_label}\n"
                    f"**Durée** : {duration_label}\n\n"
                    "Pour l'utiliser : `/code utiliser` sur un de tes serveurs."
                ),
                color=0xa855f7,
                timestamp=datetime.now(timezone.utc),
            )
            await destinataire.send(embed=dm_embed)
        except (discord.Forbidden, discord.HTTPException):
            pass


async def setup(bot: commands.Bot):
    await bot.add_cog(PremiumCodesCog(bot))
