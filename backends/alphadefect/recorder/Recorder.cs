using System.Reflection;
using System.Security.Cryptography;
using System.Text.Json;
using Godot;
using HarmonyLib;
using MegaCrit.Sts2.Core.CardSelection;
using MegaCrit.Sts2.Core.Combat;
using MegaCrit.Sts2.Core.Debug;
using MegaCrit.Sts2.Core.Entities.CardRewardAlternatives;
using MegaCrit.Sts2.Core.Entities.Cards;
using MegaCrit.Sts2.Core.Entities.Creatures;
using MegaCrit.Sts2.Core.Entities.Merchant;
using MegaCrit.Sts2.Core.Entities.Models;
using MegaCrit.Sts2.Core.Entities.Players;
using MegaCrit.Sts2.Core.Entities.Potions;
using MegaCrit.Sts2.Core.Events;
using MegaCrit.Sts2.Core.GameActions;
using MegaCrit.Sts2.Core.GameActions.Multiplayer;
using MegaCrit.Sts2.Core.Map;
using MegaCrit.Sts2.Core.Modding;
using MegaCrit.Sts2.Core.Models;
using MegaCrit.Sts2.Core.Multiplayer.Game;
using MegaCrit.Sts2.Core.Nodes.Cards.Holders;
using MegaCrit.Sts2.Core.Nodes.Rooms;
using MegaCrit.Sts2.Core.Nodes.Screens.CardSelection;
using MegaCrit.Sts2.Core.Rooms;
using MegaCrit.Sts2.Core.Rewards;
using MegaCrit.Sts2.Core.Runs;
using MegaCrit.Sts2.Core.Saves;
using MegaCrit.Sts2.Core.Saves.Managers;

namespace Sts2.AgentLab;

[ModInitializer(nameof(Initialize))]
public static class Recorder
{
    private static readonly JsonSerializerOptions JsonOptions = new(JsonSerializerDefaults.Web);
    private static readonly AccessTools.FieldRef<NCardRewardSelectionScreen, IReadOnlyList<CardCreationResult>> CardOffers =
        AccessTools.FieldRefAccess<NCardRewardSelectionScreen, IReadOnlyList<CardCreationResult>>("_options");
    private static readonly AccessTools.FieldRef<NCardRewardSelectionScreen, IReadOnlyList<CardRewardAlternative>> CardAlternatives =
        AccessTools.FieldRefAccess<NCardRewardSelectionScreen, IReadOnlyList<CardRewardAlternative>>("_extraOptions");
    private static RunState? run;
    private static string? directory;
    private static int sequence;
    private static int checkpoint;
    private static bool ended;
    private static RewardsSet? rewards;
    private static readonly HashSet<Reward> RewardAttempts = [];
    private static IReadOnlyList<CardModel>? selectionOffers;
    private static bool rewardCardPicked;

    public static void Initialize()
    {
        var harmony = new Harmony("sts2-agent-lab.run-recorder");
        Hook(typeof(RunManager), nameof(RunManager.SetUpNewSingleplayer), nameof(NewRun), prefix: false);
        Hook(typeof(RunManager), nameof(RunManager.SetUpSavedSingleplayer), nameof(LoadedRun));
        Hook(typeof(RunManager), nameof(RunManager.OnEnded), nameof(EndRun));
        Hook(typeof(ActionExecutor), ".ctor", nameof(AttachActions), [typeof(ActionQueueSet)], prefix: false);
        Hook(typeof(CombatManager), nameof(CombatManager.SetReadyToEndTurn), nameof(EndTurn));
        Hook(typeof(RunSaveManager), nameof(RunSaveManager.SaveRun), nameof(SavePoint), [typeof(SerializableRun), typeof(bool)]);
        Hook(typeof(NEventRoom), nameof(NEventRoom.OptionButtonClicked), nameof(EventPicked));
        Hook(typeof(RewardsSetSynchronizer), nameof(RewardsSetSynchronizer.BeginRewardsSet), nameof(RewardsOpened));
        Hook(typeof(RewardsSetSynchronizer), nameof(RewardsSetSynchronizer.SelectLocalReward), nameof(RewardPicked));
        Hook(typeof(RunManager), nameof(RunManager.ProceedFromTerminalRewardsScreen), nameof(RewardsLeft));
        Hook(typeof(RewardsSetSynchronizer), nameof(RewardsSetSynchronizer.SkipLocalRewardsSet), nameof(RewardsLeft));
        Hook(typeof(ActChangeSynchronizer), nameof(ActChangeSynchronizer.SetLocalPlayerReady), nameof(RewardsLeft));
        Hook(typeof(NCardRewardSelectionScreen), "SelectCard", nameof(CardPicked));
        Hook(typeof(NCardRewardSelectionScreen), "OnAlternateRewardSelected", nameof(CardAlternativePicked));
        Hook(typeof(RestSiteSynchronizer), nameof(RestSiteSynchronizer.ChooseLocalOption), nameof(RestPicked));
        Hook(typeof(MerchantEntry), nameof(MerchantEntry.OnTryPurchaseUnsynchronized), nameof(MerchantPicked));
        Hook(typeof(NMerchantRoom), "OnProceedButtonReleased", nameof(MerchantLeft));
        Hook(typeof(TreasureRoomRelicSynchronizer), nameof(TreasureRoomRelicSynchronizer.PickRelicLocally), nameof(TreasurePicked));
        Hook(typeof(NChooseACardSelectionScreen), nameof(NChooseACardSelectionScreen.ShowScreen), nameof(CaptureSelectionOffers));
        Hook(typeof(NSimpleCardSelectScreen), nameof(NSimpleCardSelectScreen.Create), nameof(SimpleSelectionOffers),
            [typeof(IReadOnlyList<CardCreationResult>), typeof(CardSelectorPrefs)]);
        Hook(typeof(NSimpleCardSelectScreen), nameof(NSimpleCardSelectScreen.Create), nameof(CaptureSelectionOffers),
            [typeof(IReadOnlyList<CardModel>), typeof(CardSelectorPrefs)]);
        Hook(typeof(PlayerChoiceSynchronizer), nameof(PlayerChoiceSynchronizer.SyncLocalChoice), nameof(CommitSelection));
        GD.Print("[Agent Lab Recorder] ready");

        void Hook(Type owner, string method, string handler, Type[]? parameters = null, bool prefix = true)
        {
            MethodBase? target = method == ".ctor" ? AccessTools.Constructor(owner, parameters) : AccessTools.Method(owner, method, parameters);
            var patch = new HarmonyMethod(typeof(Recorder), handler);
            harmony.Patch(target ?? throw new MissingMethodException(owner.FullName, method),
                prefix: prefix ? patch : null, postfix: prefix ? null : patch);
        }
    }

    private static void NewRun(RunState state) => Guard(() => Start(state, resumed: false));
    private static void LoadedRun(RunState state) => Guard(() => Start(state, resumed: true));

    private static void Start(RunState state, bool resumed)
    {
        directory = null;
        if (state.Players.Count != 1) return;
        run = state;
        sequence = 0;
        checkpoint = 0;
        ended = false;
        rewards = null;
        RewardAttempts.Clear();
        selectionOffers = null;
        rewardCardPicked = false;
        var release = ReleaseInfoManager.Instance.ReleaseInfo ?? throw new InvalidOperationException("Game release unavailable");
        var assembly = typeof(RunManager).Assembly.Location;
        using var image = File.OpenRead(assembly);
        var root = System.Environment.GetEnvironmentVariable("STS2_RUN_RECORDINGS") ??
            Path.Combine(OS.GetUserDataDir(), "agent-lab-recordings");
        var destination = Path.Combine(root, $"{DateTime.UtcNow:yyyyMMddTHHmmssZ}-{Guid.NewGuid():N}");
        Directory.CreateDirectory(destination);
        directory = destination;
        Write(new
        {
            kind = "run", schema = 1, seed = state.Rng.StringSeed,
            gameVersion = release.Version, gameCommit = release.Commit,
            gameSha256 = Convert.ToHexString(SHA256.HashData(image)).ToLowerInvariant(),
            character = state.Players[0].Character.Id.Entry, ascension = state.AscensionLevel,
            mode = state.GameMode.ToString(), custom = state.IsCustomGame,
            modifiers = state.Modifiers.Select(item => item.Id.Entry).ToArray(),
            unlock = state.UnlockState.ToSerializable(), resumed
        });
        GD.Print($"[Agent Lab Recorder] {destination}");
    }

    private static bool Recording => directory != null && !ended && ReferenceEquals(run, RunManager.Instance.DebugOnlyGetState());

    private static void EndRun(bool isVictory) => Guard(() =>
    {
        if (!Recording) return;
        Write(new { kind = "terminal", sequence, victory = isVictory, state = State(run!) });
        ended = true;
    });

    private static void SavePoint(SerializableRun save, bool isMultiplayer) => Guard(() =>
    {
        if (isMultiplayer || !Recording) return;
        var file = $"save-{checkpoint++:D4}.json";
        var target = Path.Combine(directory!, file);
        File.WriteAllText(target + ".tmp", JsonSerializationUtility.ToJson(save));
        File.Move(target + ".tmp", target);
        Write(new { kind = "save", sequence, file, floor = run!.TotalFloor, postCombat = save.PreFinishedRoom != null });
    });

    private static void Write(object value) =>
        File.AppendAllText(Path.Combine(directory!, "decisions.jsonl"), JsonSerializer.Serialize(value, JsonOptions) + "\n");

    private static void Guard(Action capture)
    {
        try { capture(); }
        catch (Exception error)
        {
            GD.PushError($"[Agent Lab Recorder] {error}");
            if (directory == null) return;
            try { Write(new { kind = "gap", sequence, reason = error.Message }); }
            catch (Exception failure) { GD.PushError($"[Agent Lab Recorder] Could not write gap: {failure}"); }
        }
    }

    private static void Decision(string phase, object?[] action, IEnumerable<object?[]>? candidates = null,
        IEnumerable<object[]>? map = null)
    {
        if (!Recording) return;
        Write(new { kind = "decision", sequence = ++sequence, phase, action, candidates, map, state = State(run!) });
    }

    private static object State(RunState state)
    {
        var player = state.Players[0];
        var creature = player.Creature;
        var combat = CombatManager.Instance.IsInProgress ? player.PlayerCombatState : null;
        return new
        {
            act = state.CurrentActIndex, floor = state.TotalFloor,
            coord = state.CurrentMapCoord is { } coord ? new[] { coord.row, coord.col } : null,
            hp = creature.CurrentHp, maxHp = creature.MaxHp, gold = player.Gold,
            deck = player.Deck.Cards.Select(Card).ToArray(),
            relics = player.Relics.Select(relic => relic.Id.Entry).ToArray(),
            potions = player.PotionSlots.Select(potion => potion?.Id.Entry).ToArray(),
            combat = combat == null ? null : new
            {
                turn = combat.TurnNumber, energy = combat.Energy, block = creature.Block, stars = combat.Stars,
                powers = Powers(creature), hand = combat.Hand.Cards.Select(card => Card(card, inHand: true)).ToArray(),
                discard = combat.DiscardPile.Cards.Select(Card).ToArray(), exhaust = combat.ExhaustPile.Cards.Select(Card).ToArray(),
                drawCount = combat.DrawPile.Cards.Count,
                enemies = Enemies(player).Select(enemy => new
                {
                    id = enemy.Monster?.Id.Entry, hp = enemy.CurrentHp, maxHp = enemy.MaxHp,
                    block = enemy.Block, alive = enemy.IsAlive, powers = Powers(enemy),
                    move = enemy.IsAlive ? enemy.Monster?.NextMove?.StateId : null
                }).ToArray()
            }
        };
    }

    private static object Card(CardModel card) => Card(card, inHand: false);
    private static object Card(CardModel card, bool inHand) => new
    {
        id = card.Id.Entry, up = card.CurrentUpgradeLevel, ench = card.Enchantment?.Id.Entry,
        replay = card.BaseReplayCount,
        cost = inHand ? (card.EnergyCost.CostsX ? -1 : card.EnergyCost.GetWithModifiers(CostModifiers.All)) : (int?)null
    };
    private static object[][] Powers(Creature creature) =>
        creature.Powers.Select(power => new object[] { power.Id.Entry, power.Amount }).ToArray();
    private static List<Creature> Enemies(Player player) =>
        player.Creature.CombatState!.Creatures.Where(creature => creature.Side != player.Creature.Side).ToList();
    private static int? Target(List<Creature> enemies, Creature? creature) =>
        creature != null && enemies.IndexOf(creature) is var index && index >= 0 ? index : null;

    private static void AttachActions(ActionExecutor __instance) => __instance.BeforeActionExecuted += BeforeAction;

    private static void BeforeAction(GameAction action) => Guard(() =>
    {
        if (!Recording) return;
        var player = run!.Players[0];
        if (action.OwnerId != player.NetId) return;
        if (action is VoteForMapCoordAction vote && ((NetVoteForMapCoordAction)vote.ToNetAction()).destination is { } destination)
        {
            Decision("Map", ["map", destination.coord.row, destination.coord.col],
                MapOptions(run).Select(point => new object?[] { "map", point.coord.row, point.coord.col }),
                VisibleMap(run.Map));
            return;
        }
        bool fighting = CombatManager.Instance.IsInProgress;
        var enemies = fighting ? Enemies(player) : [];
        var hand = fighting ? player.PlayerCombatState!.Hand.Cards.ToList() : [];
        object?[]? picked = action switch
        {
            PlayCardAction play when hand.IndexOf(play.NetCombatCard.ToCardModelOrNull()!) is var index && index >= 0
                && hand[index].CanPlay(out _, out _) && hand[index].CanPlayTargeting(play.Target)
                => ["play", index, Target(enemies, play.Target)],
            UsePotionAction potion when fighting => ["potion", potion.PotionIndex, Target(enemies, player.Creature.CombatState?.GetCreature(potion.TargetId))],
            DiscardPotionGameAction discard when fighting => ["discard_potion", ((NetDiscardPotionGameAction)discard.ToNetAction()).potionSlotIndex],
            UsePotionAction potion => ["potion", player.PotionSlots[(int)potion.PotionIndex]?.Id.Entry, null],
            DiscardPotionGameAction discard => ["discard_potion", player.PotionSlots[(int)((NetDiscardPotionGameAction)discard.ToNetAction()).potionSlotIndex]?.Id.Entry],
            _ => null
        };
        if (picked != null) Decision(fighting ? "Combat" : "RunPotion", picked,
            fighting ? CombatOptions(player, hand, enemies, picked) : null);
    });

    private static void EndTurn(CombatManager __instance, Player player) => Guard(() =>
    {
        if (!Recording || player != run!.Players[0] || player.PlayerCombatState is not { Phase: PlayerTurnPhase.Play } combat ||
            __instance.IsPlayerReadyToEndTurn(player) || !player.Creature.IsAlive) return;
        object?[] action = ["end_turn"];
        Decision("Combat", action, CombatOptions(player, combat.Hand.Cards.ToList(), Enemies(player), action));
    });

    private static IEnumerable<object?[]> CombatOptions(Player player, List<CardModel> hand, List<Creature> enemies, object?[] picked)
    {
        var targets = new Creature?[] { null }.Concat(player.Creature.CombatState!.Creatures.Where(creature => creature.IsAlive)).ToArray();
        for (int index = 0; index < hand.Count; index++)
        {
            var card = hand[index];
            if (!card.CanPlay(out _, out _)) continue;
            foreach (var target in targets.Where(card.CanPlayTargeting))
                yield return ["play", index, Target(enemies, target)];
        }
        for (int index = 0; index < player.PotionSlots.Count; index++)
        {
            if (player.PotionSlots[index] is not { } potion || !player.CanUseOrRemovePotions ||
                (potion.IsQueued && !(picked[0] is "potion" && Convert.ToInt32(picked[1]) == index)) ||
                !potion.PassesCustomUsabilityCheck ||
                potion.Usage is not (PotionUsage.AnyTime or PotionUsage.CombatOnly)) continue;
            foreach (var target in targets.Where(potion.IsValidTarget))
                yield return ["potion", index, Target(enemies, target)];
        }
        yield return ["end_turn"];
    }

    private static IEnumerable<MapPoint> MapOptions(RunState state)
    {
        var map = state.Map;
        if (state.CurrentMapCoord is not { } previous) return [map.StartingMapPoint];
        if (map.SecondBossMapPoint != null && previous == map.BossMapPoint.coord) return [map.SecondBossMapPoint];
        if (previous.row == map.GetRowCount() - 1) return [map.BossMapPoint];
        return map.GetPoint(previous) is { } point ? MapTravel.GetTravelablePointsFrom(state, point) : [map.StartingMapPoint];
    }

    private static IEnumerable<object[]> VisibleMap(ActMap map)
    {
        var points = map.GetAllMapPoints().Append(map.StartingMapPoint).Append(map.BossMapPoint);
        if (map.SecondBossMapPoint is { } second) points = points.Append(second);
        return points.Distinct().OrderBy(point => point.coord.row).ThenBy(point => point.coord.col)
            .Select(point => new object[]
            {
                point.coord.row, point.coord.col, point.PointType.ToString(),
                point.Children.Select(child => child.coord.col).Order().ToArray()
            });
    }

    private static void EventPicked(EventOption option) => Guard(() =>
    {
        if (!Recording || option.IsLocked) return;
        var current = RunManager.Instance.EventSynchronizer.GetLocalEvent();
        if (current.IsFinished && option.IsProceed)
        {
            Write(new { kind = "ui", sequence, action = "proceed_from_finished_event" });
            return;
        }
        Decision("Event", ["event", option.TextKey], current.CurrentOptions.Where(item => !item.IsLocked)
            .Select(item => new object?[] { "event", item.TextKey }));
    });

    private static void RewardsOpened(RewardsSet set)
    {
        rewards = set;
        RewardAttempts.Clear();
    }
    private static object?[] DescribeReward(Reward reward) => reward switch
    {
        GoldReward gold => ["reward", "GOLD", gold.Amount],
        PotionReward potion => ["reward", "POTION", potion.Potion?.Id.Entry],
        RelicReward relic => ["reward", "RELIC", relic.Relic?.Id.Entry],
        CardReward cards => ["reward", "CARDS", cards.Cards.Select(CardName).ToArray()],
        _ => ["reward", reward.GetType().Name, null]
    };
    private static string CardName(CardModel card) => card.Id.Entry + (card.CurrentUpgradeLevel > 0 ? "+" : "");
    private static IEnumerable<object?[]> RewardOptions(RewardsSet set) =>
        set.Rewards.Where(reward => !reward.SuccessfullySelected && !RewardAttempts.Contains(reward) &&
            (reward is not PotionReward || set.Player.HasOpenPotionSlots)).Select(DescribeReward)
            .Concat(set.DisallowSkipping ? [] : [new object?[] { "leave" }]);
    private static void RewardPicked(Reward reward) => Guard(() =>
    {
        if (!Recording || reward.SuccessfullySelected || (reward is PotionReward && !reward.Player.HasOpenPotionSlots)) return;
        Decision("Rewards", DescribeReward(reward), rewards == null ? null : RewardOptions(rewards));
        RewardAttempts.Add(reward);
    });
    private static void RewardsLeft() => Guard(() =>
    {
        if (rewards == null) return;
        Decision("Rewards", ["leave"], RewardOptions(rewards));
        rewards = null;
        RewardAttempts.Clear();
    });

    private static object?[] CardChoice(CardModel card) => ["card_reward", card.Id.Entry, card.CurrentUpgradeLevel];
    private static object?[] AlternativeChoice(CardRewardAlternative option) => ["card_alt", "ALT:" + option.OptionId.ToUpperInvariant()];
    private static IEnumerable<object?[]> CardRewardOptions(NCardRewardSelectionScreen screen) =>
        CardOffers(screen).Select(offer => CardChoice(offer.Card)).Concat(CardAlternatives(screen).Select(AlternativeChoice));
    private static void CardPicked(NCardRewardSelectionScreen __instance, NCardHolder cardHolder) => Guard(() =>
    {
        if (cardHolder.CardModel is { } card)
        {
            Decision("CardReward", CardChoice(card), CardRewardOptions(__instance));
            rewardCardPicked = true;
        }
    });
    private static void CardAlternativePicked(NCardRewardSelectionScreen __instance, int index) => Guard(() =>
    {
        Decision("CardReward", AlternativeChoice(CardAlternatives(__instance)[index]), CardRewardOptions(__instance));
        rewardCardPicked = true;
    });

    private static void RestPicked(RestSiteSynchronizer __instance, int index) => Guard(() =>
    {
        var options = __instance.GetLocalOptions();
        if (index >= 0 && index < options.Count && options[index].IsEnabled)
            Decision("RestSite", ["rest", options[index].OptionId]);
    });

    private static object?[] MerchantChoice(MerchantEntry entry) => entry switch
    {
        MerchantCardEntry card when card.CreationResult?.Card is { } model => ["buy", "CARD", CardName(model), entry.Cost],
        MerchantPotionEntry potion => ["buy", "POTION", potion.Model?.Id.Entry, entry.Cost],
        MerchantRelicEntry relic => ["buy", "RELIC", relic.Model?.Id.Entry, entry.Cost],
        MerchantCardRemovalEntry => ["buy", "REMOVAL", null, entry.Cost],
        _ => throw new NotSupportedException($"Merchant entry {entry.GetType().Name}")
    };
    private static IEnumerable<object?[]> MerchantOptions(MerchantInventory inventory, Player player) =>
        inventory.AllEntries.Where(entry => entry.IsStocked && entry.EnoughGold &&
            (entry is not MerchantPotionEntry || player.HasOpenPotionSlots)).Select(MerchantChoice).Append(["leave"]);
    private static void MerchantPicked(MerchantEntry __instance, MerchantInventory? inventory, bool ignoreCost) => Guard(() =>
    {
        if (!Recording || inventory == null || !__instance.IsStocked || (!ignoreCost && !__instance.EnoughGold)) return;
        var player = run!.Players[0];
        if (__instance is MerchantPotionEntry && !player.HasOpenPotionSlots) return;
        Decision("Shop", MerchantChoice(__instance), MerchantOptions(inventory, player));
    });
    private static void MerchantLeft() => Guard(() =>
    {
        if (!Recording || run!.CurrentRoom is not MerchantRoom) return;
        var inventory = RunManager.Instance.MerchantSynchronizer.GetLocalInventory();
        Decision("Shop", ["leave"], MerchantOptions(inventory, run.Players[0]));
    });
    private static void TreasurePicked(TreasureRoomRelicSynchronizer __instance, int? index) => Guard(() =>
    {
        if (__instance.CurrentRelics is not { } relics || (index.HasValue && (index < 0 || index >= relics.Count))) return;
        var options = relics.Select(relic => new object?[] { "relic", relic.Id.Entry }).Append(["skip_relic"]);
        Decision("Treasure", index is int picked ? ["relic", relics[picked].Id.Entry] : ["skip_relic"], options);
    });

    private static void CaptureSelectionOffers(IReadOnlyList<CardModel> cards) => selectionOffers = cards.ToArray();
    private static void SimpleSelectionOffers(IReadOnlyList<CardCreationResult> cards) =>
        CaptureSelectionOffers(cards.Select(card => card.Card).ToArray());

    private static void CommitSelection(Player player, PlayerChoiceResult result) => Guard(() =>
    {
        if (!Recording || player != run!.Players[0]) return;
        if (rewardCardPicked && result.ChoiceType == PlayerChoiceType.Index)
        {
            rewardCardPicked = false;
            return;
        }
        var offers = selectionOffers;
        selectionOffers = null;
        if (result.ChoiceType == PlayerChoiceType.Index && offers == null)
            throw new NotSupportedException("Unrecognized indexed card selection");
        if (result.ChoiceType == PlayerChoiceType.Player)
            throw new NotSupportedException("Player selection is unavailable in the replay recorder");
        var selected = result.ChoiceType == PlayerChoiceType.Index
            ? result.AsIndexes().Where(index => index >= 0).Select(index => offers![index]).ToArray()
            : result.AsCards(result.ChoiceType).ToArray();
        var picked = selected.Select(card =>
        {
            var nativePool = offers ?? card.Pile?.Cards;
            var matching = nativePool?.Where(candidate => CardName(candidate) == CardName(card)).ToList();
            var occurrence = matching?.IndexOf(card);
            return new object?[] { card.Id.Entry, card.CurrentUpgradeLevel, occurrence, matching?.Count };
        }).ToArray();
        Decision("CardSelect", ["select_cards", picked],
            offers?.Select(card => new object?[] { "select", card.Id.Entry, card.CurrentUpgradeLevel }));
    });
}
