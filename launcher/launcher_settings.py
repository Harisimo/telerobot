from dataclasses import dataclass, replace


@dataclass(frozen=True)
class LauncherSettings:
    """Desired launcher inputs, independent of any desktop or browser UI."""

    workspace_scale: str = "1:1 (Normal)"
    gripper_trigger_mode: str = "Press Trigger to Open"
    motion_smoothing: str = "Balanced"
    gripper_speed_mode: str = "Normal"
    dummy_mode: bool = False
    no_cameras_mode: bool = False
    debug_logs: bool = False
    camera_resolution: str = "640x480"
    camera_fps: str = "30"
    recording_enabled: bool = True
    repository_id: str = "my_org/telerobot_data"
    dataset_name: str = "telerobot_data"
    task: str = "Teleoperated robot demonstration"
    push_to_hub: bool = False

    def updated(self, **changes):
        """Return a new settings value so in-flight snapshots stay stable."""
        unknown = set(changes) - set(self.__dataclass_fields__)
        if unknown:
            raise ValueError(f"Unknown launcher settings: {', '.join(sorted(unknown))}")
        return replace(self, **changes)
