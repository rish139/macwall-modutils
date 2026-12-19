// HUD Painter importer fix: inkstyle resources that import
// base\\gameplay\\gui\\common\\main_colors.inkstyle (directly or through another style)
// keep a stale copy of every resolved MainColors.* colour. This service rewrites the
// MainColors.* inkStylePropertyReference values of those resources from the active HUD Painter
// preset, and repaints them when HUD Painter applies a preset.
//
// Target list generated from importers.json (97 paths, 76 direct / 21 transitive).
module HudPainter

public class HPImporterFixEntry extends IScriptable {
  public let path: ResRef;
  public let label: String;
  public let originalStyles: array<inkStyle>;
  public let hasOriginal: Bool;
}

public class HPImporterFix extends ScriptableService {
  private let entries: array<ref<HPImporterFixEntry>>;
  // Preset colours are read once (two JSON files) and reused for all importers; refreshed on Apply.
  private let cachedColors: array<ref<HudPainterColorItem>>;
  private let colorsReady: Bool;

  private cb func OnLoad() {
    this.RegisterEntries();
    GameInstance.GetCallbackSystem()
      .RegisterCallback(n"Resource/Loaded", this, n"OnImporterLoaded")
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\components\\slots_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\components\\toggles_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\corp_generic.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\corp_zetatech.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\damage_types.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\dialogs_popups.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\fullscreen_list_items.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\main_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\mappins.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\stats_colors_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\style_stealth.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\styles\\interactable_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\styles\\panel.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\styles\\shard.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\styles\\tutorial.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\tooltip\\tooltip_hud.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\tooltip\\tooltip_menu.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\common\\tooltip\\tooltip_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\codex\\codex_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\crafting\\crafting_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\dlc\\assets\\dlc_content.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\dlc\\patch_notes.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\emporium\\emporium_features_popup.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\fullscreen_main_colors.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\glamdoc\\glamdoc_poor.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\hacking_minigame\\hacking_minigame_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\hub_menu\\hub_menu_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\inventory\\backpack_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\inventory\\inventory_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\main_menu\\character_creation.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\main_menu\\gog_popup_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\main_menu\\load_game_menu.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\main_menu\\pitch_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\perks\\new_perks_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\perks\\perks_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\perks\\perks_style_colors.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\perks\\perks_tabs.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\phone_quest_menu\\messenger.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\quest_log\\journal_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\quest_log\\questlogstyle.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\ripperdoc\\ripperdoc_poor.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\settings\\controlls.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\settings\\settings.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\stats\\player_stats_screen.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\wardrobe\\wardrobe_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\fullscreen\\world_map\\world_map_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\quests\\assets\\briefing.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\quests\\assets\\q115_health_stats_ripperdoc_monitor.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\ammo_counter\\ammo_counter.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\braindance\\braindance_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\camera_hud\\cctv_hud.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\connected_devices\\connected_devices_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\crosshair\\crosshair_colors.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\cyberware_breach\\cyberware_breach_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\damage_indicator\\style_damage_indicator.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\dpad_hint\\dpad_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\healthbar\\barscolors.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\healthbar\\nameplatecolors.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\healthbar\\playerhealthbar_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\hud_progress_bar\\progress_bar.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\interactions\\contacts.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\interactions\\dialogchoicesstyle.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\mappins\\interaction\\quick_hack_mappin.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\mappins\\mappincolors.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\minimap\\minimap.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\notifications\\item_preview_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\notifications\\item_quantity_picker_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\notifications\\notification.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\notifications\\stats_progress_notification.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\notifications\\vendor_confirmation_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\phone\\hud_phone_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\quests\\quest.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\quickhacks\\quickhack_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\radial_wheel\\emporium_pattern_tutorial_panel.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\radial_wheel\\radial_styles.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\scanning\\scanning_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\staminabar\\staminabar_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\time_skip\\time_skip.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\vehicle\\v_standard2_thorton_galena\\thorton_styles.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\vehicle_control\\vehicles.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\widgets\\wanted\\colors_wanted.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\computers\\computer.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\computers\\computer_acitve.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\data_terms\\data_term.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\intercom\\call_button_styles.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\internet\\home\\home_page_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\internet\\templates\\vehicles\\vehicle_website_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\radio\\radio_ui.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\vending_machines\\gunmachine_button_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\vending_machines\\jukebox_button_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"base\\gameplay\\gui\\world\\vending_machines\\vendingmachine_style.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"ep1\\gameplay\\gui\\widgets\\crosshairs\\scopes\\rasetsu\\rasetsu.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"ep1\\gameplay\\gui\\widgets\\crosshairs\\scopes\\scope_06\\scope_06.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"ep1\\gameplay\\gui\\world\\computers\\computer_acitve_oa.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"ep1\\gameplay\\gui\\world\\computers\\computer_bunker.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"ep1\\gameplay\\gui\\world\\computers\\computer_bunker_interactive.inkstyle"))
      .AddTarget(ResourceTarget.Path(r"ep1\\gameplay\\gui\\world\\computers\\computer_oa.inkstyle"));
  }

  public static func Get() -> ref<HPImporterFix> {
    return GameInstance.GetScriptableServiceContainer().GetService(n"HudPainter.HPImporterFix") as HPImporterFix;
  }

  private final func RegisterEntries() -> Void {
    this.AddEntry(r"base\\gameplay\\gui\\common\\components\\slots_style.inkstyle", "common/components/slots_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\components\\toggles_style.inkstyle", "common/components/toggles_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\corp_generic.inkstyle", "common/corp_generic.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\corp_zetatech.inkstyle", "common/corp_zetatech.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\damage_types.inkstyle", "common/damage_types.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\dialogs_popups.inkstyle", "common/dialogs_popups.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\fullscreen_list_items.inkstyle", "common/fullscreen_list_items.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\main_style.inkstyle", "common/main_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\mappins.inkstyle", "common/mappins.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\stats_colors_style.inkstyle", "common/stats_colors_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\style_stealth.inkstyle", "common/style_stealth.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\styles\\interactable_style.inkstyle", "common/styles/interactable_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\styles\\panel.inkstyle", "common/styles/panel.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\styles\\shard.inkstyle", "common/styles/shard.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\styles\\tutorial.inkstyle", "common/styles/tutorial.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\tooltip\\tooltip_hud.inkstyle", "common/tooltip/tooltip_hud.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\tooltip\\tooltip_menu.inkstyle", "common/tooltip/tooltip_menu.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\common\\tooltip\\tooltip_style.inkstyle", "common/tooltip/tooltip_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\codex\\codex_style.inkstyle", "fullscreen/codex/codex_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\crafting\\crafting_style.inkstyle", "fullscreen/crafting/crafting_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\dlc\\assets\\dlc_content.inkstyle", "fullscreen/dlc/assets/dlc_content.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\dlc\\patch_notes.inkstyle", "fullscreen/dlc/patch_notes.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\emporium\\emporium_features_popup.inkstyle", "fullscreen/emporium/emporium_features_popup.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\fullscreen_main_colors.inkstyle", "fullscreen/fullscreen_main_colors.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\glamdoc\\glamdoc_poor.inkstyle", "fullscreen/glamdoc/glamdoc_poor.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\hacking_minigame\\hacking_minigame_style.inkstyle", "fullscreen/hacking_minigame/hacking_minigame_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\hub_menu\\hub_menu_style.inkstyle", "fullscreen/hub_menu/hub_menu_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\inventory\\backpack_style.inkstyle", "fullscreen/inventory/backpack_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\inventory\\inventory_style.inkstyle", "fullscreen/inventory/inventory_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\main_menu\\character_creation.inkstyle", "fullscreen/main_menu/character_creation.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\main_menu\\gog_popup_style.inkstyle", "fullscreen/main_menu/gog_popup_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\main_menu\\load_game_menu.inkstyle", "fullscreen/main_menu/load_game_menu.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\main_menu\\pitch_style.inkstyle", "fullscreen/main_menu/pitch_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\perks\\new_perks_style.inkstyle", "fullscreen/perks/new_perks_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\perks\\perks_style.inkstyle", "fullscreen/perks/perks_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\perks\\perks_style_colors.inkstyle", "fullscreen/perks/perks_style_colors.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\perks\\perks_tabs.inkstyle", "fullscreen/perks/perks_tabs.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\phone_quest_menu\\messenger.inkstyle", "fullscreen/phone_quest_menu/messenger.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\quest_log\\journal_style.inkstyle", "fullscreen/quest_log/journal_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\quest_log\\questlogstyle.inkstyle", "fullscreen/quest_log/questlogstyle.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\ripperdoc\\ripperdoc_poor.inkstyle", "fullscreen/ripperdoc/ripperdoc_poor.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\settings\\controlls.inkstyle", "fullscreen/settings/controlls.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\settings\\settings.inkstyle", "fullscreen/settings/settings.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\stats\\player_stats_screen.inkstyle", "fullscreen/stats/player_stats_screen.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\wardrobe\\wardrobe_style.inkstyle", "fullscreen/wardrobe/wardrobe_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\fullscreen\\world_map\\world_map_style.inkstyle", "fullscreen/world_map/world_map_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\quests\\assets\\briefing.inkstyle", "quests/assets/briefing.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\quests\\assets\\q115_health_stats_ripperdoc_monitor.inkstyle", "quests/assets/q115_health_stats_ripperdoc_monitor.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\ammo_counter\\ammo_counter.inkstyle", "widgets/ammo_counter/ammo_counter.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\braindance\\braindance_style.inkstyle", "widgets/braindance/braindance_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\camera_hud\\cctv_hud.inkstyle", "widgets/camera_hud/cctv_hud.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\connected_devices\\connected_devices_style.inkstyle", "widgets/connected_devices/connected_devices_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\crosshair\\crosshair_colors.inkstyle", "widgets/crosshair/crosshair_colors.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\cyberware_breach\\cyberware_breach_style.inkstyle", "widgets/cyberware_breach/cyberware_breach_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\damage_indicator\\style_damage_indicator.inkstyle", "widgets/damage_indicator/style_damage_indicator.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\dpad_hint\\dpad_style.inkstyle", "widgets/dpad_hint/dpad_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\healthbar\\barscolors.inkstyle", "widgets/healthbar/barscolors.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\healthbar\\nameplatecolors.inkstyle", "widgets/healthbar/nameplatecolors.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\healthbar\\playerhealthbar_style.inkstyle", "widgets/healthbar/playerhealthbar_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\hud_progress_bar\\progress_bar.inkstyle", "widgets/hud_progress_bar/progress_bar.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\interactions\\contacts.inkstyle", "widgets/interactions/contacts.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\interactions\\dialogchoicesstyle.inkstyle", "widgets/interactions/dialogchoicesstyle.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\mappins\\interaction\\quick_hack_mappin.inkstyle", "widgets/mappins/interaction/quick_hack_mappin.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\mappins\\mappincolors.inkstyle", "widgets/mappins/mappincolors.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\minimap\\minimap.inkstyle", "widgets/minimap/minimap.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\notifications\\item_preview_style.inkstyle", "widgets/notifications/item_preview_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\notifications\\item_quantity_picker_style.inkstyle", "widgets/notifications/item_quantity_picker_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\notifications\\notification.inkstyle", "widgets/notifications/notification.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\notifications\\stats_progress_notification.inkstyle", "widgets/notifications/stats_progress_notification.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\notifications\\vendor_confirmation_style.inkstyle", "widgets/notifications/vendor_confirmation_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\phone\\hud_phone_style.inkstyle", "widgets/phone/hud_phone_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\quests\\quest.inkstyle", "widgets/quests/quest.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\quickhacks\\quickhack_style.inkstyle", "widgets/quickhacks/quickhack_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\radial_wheel\\emporium_pattern_tutorial_panel.inkstyle", "widgets/radial_wheel/emporium_pattern_tutorial_panel.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\radial_wheel\\radial_styles.inkstyle", "widgets/radial_wheel/radial_styles.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\scanning\\scanning_style.inkstyle", "widgets/scanning/scanning_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\staminabar\\staminabar_style.inkstyle", "widgets/staminabar/staminabar_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\time_skip\\time_skip.inkstyle", "widgets/time_skip/time_skip.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\vehicle\\v_standard2_thorton_galena\\thorton_styles.inkstyle", "widgets/vehicle/v_standard2_thorton_galena/thorton_styles.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\vehicle_control\\vehicles.inkstyle", "widgets/vehicle_control/vehicles.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\widgets\\wanted\\colors_wanted.inkstyle", "widgets/wanted/colors_wanted.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\computers\\computer.inkstyle", "world/computers/computer.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\computers\\computer_acitve.inkstyle", "world/computers/computer_acitve.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\data_terms\\data_term.inkstyle", "world/data_terms/data_term.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\intercom\\call_button_styles.inkstyle", "world/intercom/call_button_styles.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\internet\\home\\home_page_style.inkstyle", "world/internet/home/home_page_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\internet\\templates\\vehicles\\vehicle_website_style.inkstyle", "world/internet/templates/vehicles/vehicle_website_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\radio\\radio_ui.inkstyle", "world/radio/radio_ui.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\vending_machines\\gunmachine_button_style.inkstyle", "world/vending_machines/gunmachine_button_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\vending_machines\\jukebox_button_style.inkstyle", "world/vending_machines/jukebox_button_style.inkstyle");
    this.AddEntry(r"base\\gameplay\\gui\\world\\vending_machines\\vendingmachine_style.inkstyle", "world/vending_machines/vendingmachine_style.inkstyle");
    this.AddEntry(r"ep1\\gameplay\\gui\\widgets\\crosshairs\\scopes\\rasetsu\\rasetsu.inkstyle", "widgets/crosshairs/scopes/rasetsu/rasetsu.inkstyle");
    this.AddEntry(r"ep1\\gameplay\\gui\\widgets\\crosshairs\\scopes\\scope_06\\scope_06.inkstyle", "widgets/crosshairs/scopes/scope_06/scope_06.inkstyle");
    this.AddEntry(r"ep1\\gameplay\\gui\\world\\computers\\computer_acitve_oa.inkstyle", "world/computers/computer_acitve_oa.inkstyle");
    this.AddEntry(r"ep1\\gameplay\\gui\\world\\computers\\computer_bunker.inkstyle", "world/computers/computer_bunker.inkstyle");
    this.AddEntry(r"ep1\\gameplay\\gui\\world\\computers\\computer_bunker_interactive.inkstyle", "world/computers/computer_bunker_interactive.inkstyle");
    this.AddEntry(r"ep1\\gameplay\\gui\\world\\computers\\computer_oa.inkstyle", "world/computers/computer_oa.inkstyle");
  }

  private final func AddEntry(path: ResRef, label: String) -> Void {
    let entry: ref<HPImporterFixEntry> = new HPImporterFixEntry();
    entry.path = path;
    entry.label = label;
    ArrayPush(this.entries, entry);
  }

  private final func FindEntry(path: ResRef) -> ref<HPImporterFixEntry> {
    for entry in this.entries {
      if Equals(entry.path, path) {
        return entry;
      };
    };
    return null;
  }

  // Keeps the deserialized styles (still holding their inkStylePropertyReference values) so that a
  // later Apply can rebuild the patched styles from the pristine copy instead of from its own output.
  private final func CacheOriginal(entry: ref<HPImporterFixEntry>, styles: array<inkStyle>) -> Void {
    ArrayClear(entry.originalStyles);
    for style in styles {
      ArrayPush(entry.originalStyles, style);
    };
    entry.hasOriginal = true;
  }

  // Public API of HudPainterStorage: Get(), GetActivePresetName(), GetDefaultPresetName(),
  // GetActivePresetData(). Only the Default-type colour items apply to importer styles.
  private final func GetDefaultColors(storage: ref<HudPainterStorage>) -> array<ref<HudPainterColorItem>> {
    let result: array<ref<HudPainterColorItem>>;
    let items: array<ref<HudPainterColorItem>> = storage.GetActivePresetData();
    for item in items {
      if Equals(item.type, HudPainterColorType.Default) {
        ArrayPush(result, item);
      };
    };
    return result;
  }

  private final func GetColorsCached(storage: ref<HudPainterStorage>) -> array<ref<HudPainterColorItem>> {
    if !this.colorsReady {
      let colors: array<ref<HudPainterColorItem>> = this.GetDefaultColors(storage);
      this.cachedColors = colors;
      this.colorsReady = ArraySize(colors) > 0;
    };
    return this.cachedColors;
  }

  private final func FindColor(colors: array<ref<HudPainterColorItem>>, name: String) -> ref<HudPainterColorItem> {
    for item in colors {
      if Equals(item.name, name) {
        return item;
      };
    };
    return null;
  }

  private final func PatchStyles(source: array<inkStyle>, colors: array<ref<HudPainterColorItem>>, out replaced: Int32) -> array<inkStyle> {
    let newStyles: array<inkStyle>;
    replaced = 0;
    for style in source {
      let newStyle: inkStyle;
      newStyle.styleID = style.styleID;
      newStyle.state = style.state;
      let newProperties: array<inkStyleProperty>;
      for property in style.properties {
        let newProperty: inkStyleProperty;
        newProperty.propertyPath = property.propertyPath;
        newProperty.value = property.value;
        if IsDefined(property.value) && Equals(VariantTypeName(property.value), n"inkStylePropertyReference") {
          let reference: inkStylePropertyReference = FromVariant<inkStylePropertyReference>(property.value);
          let color: ref<HudPainterColorItem> = this.FindColor(colors, NameToString(reference.referencedPath));
          if IsDefined(color) {
            newProperty.value = ToVariant(color.customColor);
            replaced += 1;
          };
        };
        ArrayPush(newProperties, newProperty);
      };
      newStyle.properties = newProperties;
      ArrayPush(newStyles, newStyle);
    };
    return newStyles;
  }

  // Resource/Loaded fires after deserialization and before ProcessPostLoad, like HUD Painter's own
  // OnStyleLoaded. The pristine styles are cached even when the default preset is active so that
  // Apply can repaint the importers after leaving the default preset.
  private cb func OnImporterLoaded(event: ref<ResourceEvent>) -> Void {
    if !IsDefined(event) {
      return;
    };
    let resource: ref<inkStyleResource> = event.GetResource() as inkStyleResource;
    if !IsDefined(resource) {
      return;
    };
    let entry: ref<HPImporterFixEntry> = this.FindEntry(event.GetPath());
    if !IsDefined(entry) {
      return;
    };
    if !entry.hasOriginal {
      this.CacheOriginal(entry, resource.styles);
    };
    let storage: ref<HudPainterStorage> = HudPainterStorage.Get();
    if !IsDefined(storage) {
      return;
    };
    if Equals(storage.GetActivePresetName(), storage.GetDefaultPresetName()) {
      return;
    };
    let colors: array<ref<HudPainterColorItem>> = this.GetColorsCached(storage);
    if ArraySize(colors) == 0 {
      return;
    };
    let replaced: Int32 = 0;
    resource.styles = this.PatchStyles(entry.originalStyles, colors, replaced);
    ModSettings.MacLog(s"[HPFix] loaded \(entry.label) replaced=\(replaced)");
  }

  // Called from the wrapped PatchCurrentInkStyleResource: re-process every cached importer.
  public final func ApplyImporters() -> Void {
    let storage: ref<HudPainterStorage> = HudPainterStorage.Get();
    if !IsDefined(storage) {
      return;
    };
    this.colorsReady = false; // the preset may have changed
    let requested: Int32 = 0;
    for entry in this.entries {
      if entry.hasOriginal {
        let token: ref<ResourceToken> = GameInstance.GetResourceDepot().LoadResource(entry.path);
        if IsDefined(token) {
          token.RegisterCallback(this, n"OnImporterReady");
          requested += 1;
        };
      };
    };
    ModSettings.MacLog(s"[HPFix] apply requested=\(requested)");
  }

  private cb func OnImporterReady(token: ref<ResourceToken>) -> Void {
    if !IsDefined(token) {
      return;
    };
    let resource: ref<inkStyleResource> = token.GetResource() as inkStyleResource;
    if !IsDefined(resource) {
      return;
    };
    let entry: ref<HPImporterFixEntry> = this.FindEntry(token.GetPath());
    if !IsDefined(entry) {
      return;
    };
    let storage: ref<HudPainterStorage> = HudPainterStorage.Get();
    if !IsDefined(storage) {
      return;
    };
    if !entry.hasOriginal {
      this.CacheOriginal(entry, resource.styles);
    };
    let colors: array<ref<HudPainterColorItem>> = this.GetColorsCached(storage);
    if ArraySize(colors) == 0 {
      return;
    };
    let replaced: Int32 = 0;
    resource.styles = this.PatchStyles(entry.originalStyles, colors, replaced);
    resource.RefreshResource();
    ModSettings.MacLog(s"[HPFix] applied \(entry.label) replaced=\(replaced)");
  }
}
