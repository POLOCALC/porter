import datetime
import logging
import os
import signal
import sys
import threading
import time
import yaml
import argparse
import shutil

from exceptions import ServiceExitError, FlagSetError, DiskSpaceError
import parameters as params

from telemetry.command_server import CommandServer
from porter.process_utils import stop_all

# define timestamp for data saving
timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

# create paths
path = os.path.dirname(os.path.realpath(__file__))
data_directory = os.path.join(params.home_directory, params.data_folder_name)

os.makedirs(data_directory, exist_ok=True)
indices = []
for folder in os.listdir(data_directory):
    parts = folder.split("_")
    if len(parts) == 3 and parts[0].isdigit():
        try:
            datetime.datetime.strptime(parts[1] + "_" + parts[2], "%Y%m%d_%H%M%S")
            indices.append(int(parts[0]))
        except ValueError:
            pass
suffix = max(indices, default=0) + 1  # first run is 001
if params.INCREMENTAL_FILE_PREFIX:
    working_data_directory = os.path.join(data_directory, f"{suffix:03d}_{timestamp}")
else:
    working_data_directory = os.path.join(data_directory, timestamp)

logfile_path = os.path.join(working_data_directory, params.logfile_name)
current_symlink_path = os.path.join(data_directory, params.current_symlink_name)


# create directories if they do not exist
if not os.path.exists(data_directory):
    os.mkdir(data_directory)
if not os.path.exists(working_data_directory):
    os.mkdir(working_data_directory)

# set up logging
logging.basicConfig(
    format=params.LOGGING_FORMAT_FILE,
    datefmt=params.LOGGING_DATE_FORMAT,
    level=params.LOGGING_LEVEL,
    handlers=[
        logging.FileHandler(logfile_path),
        logging.StreamHandler(sys.stdout)
    ]
)

logger = logging.getLogger(__name__)

# remove existing symlink and create a new one to the current data directory
if os.path.islink(current_symlink_path):
    os.remove(current_symlink_path)
    logger.info(f"Removed existing symlink {current_symlink_path}")
os.symlink(working_data_directory, current_symlink_path)
logger.info(f"Created symlink {current_symlink_path} -> {working_data_directory}")


# import modules that use the logger
import porter.sensors.sensors_handler as sh
import porter.threads as threads
import porter.valon as valon
from telemetry.StatusBoard import StatusBoard
from porter.windfreak.synth_hd import SynthHD


# initialize the status board
status_board = StatusBoard()


def handler(signum, frame):
    logger.error(f"Caught signal {signal.strsignal(signum)}")
    raise ServiceExitError


def capture_flag(flag):
    if flag.is_set():
        logger.error(f"Flag has been set in a Thread")
        raise FlagSetError

# arg parser for command line arguments
parser = argparse.ArgumentParser()
parser.add_argument("-c", "--config_file", type=str, help="Path to the config file", default="config/default.yml")


def main():
    logger.info("Starting main program...")
    args = parser.parse_args()
    config_file = args.config_file

    # global flags
    shutdown_flag = threading.Event()
    autostart_camera_flag = True
    autostart_poi_tracking_flag = True

    # exit code to return to the shell
    exit_code = 0

     # track only threads we start ourselves
    owned_threads = [] 

    # opening config file
    config_path = os.path.join(path, config_file)
    with open(config_path, "r") as cfg:
        config = yaml.safe_load(cfg)
        logger.info(f"Loaded configuration {config_file}")

    # POI target chosen on the RC (telemetry/rcd.py): replaces the coordinates in pointing_controller.poi
    try:
        with open("/tmp/porter_poi_target") as f:
            target = f.read().strip()
        os.remove("/tmp/porter_poi_target")
    except FileNotFoundError:
        target = "default"
    poi = (config.get("pointing_controller") or {}).get("poi")
    if poi is not None and target != "default":
        with open(os.path.join(path, "config", "poi", "targets.yml")) as f:
            poi.update(yaml.safe_load(f)["targets"][target], name=target)
        logger.info(f"POI target {target} chosen on the RC: {poi}")

    # saving the coordinates of the POI used in this run to poi.yml in the data directory
    if poi is not None and all(k in poi for k in ("latitude", "longitude", "altitude")):
        poi_path = os.path.join(working_data_directory, "poi.yml")
        with open(poi_path, "w") as f:
            yaml.safe_dump({"name":      poi.get("name"),
                            "latitude":  poi["latitude"],
                            "longitude": poi["longitude"],
                            "altitude":  poi["altitude"],
                            "source":    "rc" if target != "default" else "config"}, f, sort_keys=False)
        logger.info(f"Saved POI {poi.get('name')} to {poi_path}")

    # saving a copy of the config file in the data directory
    config_path_copy = os.path.join(working_data_directory, os.path.basename(config_file))
    with open(config_path_copy, "w") as cfg:
        yaml.dump(config, cfg)
        logger.info(f"Saved configuration {config_file} copy to {config_path_copy}")

    # define paths for sensors and camera data
    sensor_path = os.path.join(working_data_directory, params.sensors_folder_name)
    camera_path = os.path.join(working_data_directory, params.camera_folder_name)
    if not os.path.exists(sensor_path):
        os.mkdir(sensor_path)
    if not os.path.exists(camera_path):
        os.mkdir(camera_path)

    # keep catching signals during shutdown: with SIG_DFL a second SIGINT/SIGTERM
    # would kill python immediately, skipping close() and atexit, and orphan the binaries
    def _during_shutdown(signum, frame):
        logger.warning(f"Caught {signal.strsignal(signum)} during shutdown, already stopping")

    disk_guard = None

    try:
        # set up signal handlers
        for sig in params.signal_to_catch:
            signal.signal(sig, handler)
        time.sleep(1)

        global_config = config.get("global", {})
        sensors = config.get("sensors", None)
        source = config.get("source", None)
        camera = config.get("camera", None)
        pointing_controller = config.get("pointing_controller", None)

        # check for global configuration autostart parameters
        if global_config:
            logger.info(f"Found global configuration parameters")
            autostart_camera_flag       = global_config.get("autostart_camera",       True)
            autostart_poi_tracking_flag = global_config.get("autostart_poi_tracking", True)
            if autostart_camera_flag:
                logger.info(f"Global config: autostart_camera is enabled")
            else:
                logger.info(f"Global config: autostart_camera is disabled")
            if autostart_poi_tracking_flag:
                logger.info(f"Global config: autostart_poi_tracking is enabled")
            else:
                logger.info(f"Global config: autostart_poi_tracking is disabled")

        # start the StatusWriter thread
        # (telemd.py owns the XBee and reads the file written here)
        cmd_server = None
        t = threads.StatusWriter(
            status_board=status_board,
            update_rate=params.STATUS_WRITER_UPDATE_RATE,
            flag=shutdown_flag,
            daemon=False,
        )
        t.start()
        owned_threads.append(t)
        logger.info(f"StatusWriter started at {params.STATUS_WRITER_UPDATE_RATE} Hz")

        # start the DiskGuard thread
        disk_cfg = global_config.get("disk_guard", {}) if global_config else {}
        start_min = float(disk_cfg.get("start_min_free_gb", 0.3)) * 1024**3
        for p in (sensor_path, camera_path):
            free = shutil.disk_usage(p).free
            if free < start_min:
                raise DiskSpaceError(f"only {free/1024**3:.1f} GB free on {p}, "
                                     f"need {start_min/1024**3:.1f} GB to start")

        disk_guard = threads.DiskGuard(
            paths=[sensor_path, camera_path],
            status_board=status_board,
            shutdown_flag=shutdown_flag,
            config=disk_cfg,
            daemon=False,
        )
        disk_guard.start()
        owned_threads.append(disk_guard)

        # start command server thread for handling commands from remote telemetry clients
        cmd_server = CommandServer(shutdown_flag=shutdown_flag)

        # start sensor threads if sensors are configured
        if sensors is not None:
            logger.info(f"Found sensor key in config")

            logger.info("Starting sensor threads...")
            sensor_names = {}
            sensor_handler = {}
            sensor_threads = {}

            for i in sensors.keys():
                logger.info(f"Initializing sensor {i}")
                sensors_handler = sh.Handler(sensors[i])

                name = sensors[i]["name"]
                sensor_handler[name] = sensors_handler
                sensor_names[name] = name

            for i in sensor_handler.keys():
                logger.info(f"Starting thread for sensor {i}")
                t = threads.Sensors(
                    handler=sensor_handler[i],
                    flag=shutdown_flag,
                    date=timestamp,
                    path=sensor_path,
                    sensor_name=sensor_names[i],
                    status_board=status_board,
                    daemon=False,
                )
                t.start()
                owned_threads.append(t)
                sensor_threads[i] = t
                logger.info(f"Thread started for sensor {i}")

        # get the onboard gnss source if configured
        gnss_source = None
        if sensors is not None:
            for i in sensors.keys():
                if i.lower().startswith("gps"):
                    name = sensors[i]["name"]
                    gps_thread = sensor_threads.get(name)
                    if gps_thread is not None and gps_thread.ready.wait(timeout=params.SENSOR_INIT_TIMEOUT) and hasattr(gps_thread.handler, "obj"):
                        gnss_source = gps_thread.handler.obj.get_gnss_source()
                        logger.info(f"GNSS source initialized from GPS sensor")
                    else:
                        logger.error(f"GPS sensor {name} did not initialize in time, no GNSS source available")
                    break

        # start synthesizer if source is configured
        if source is not None:
            logger.info(f"Found source key in config")

            if source["name"].lower()=="valon":
                logger.info(f"Starting Valon synthesizer on port {source['config']['port']} and baudrate {source['config']['baudrate']}")
                synt = valon.Valon(source["config"]["port"], source["config"]["baudrate"])

            elif source["name"].lower()=="synthhd":
                logger.info(f"Starting SynthHD synthesizer on port {source['config']['port']}")
                synt = SynthHD(source['config']['port'])
            # check if the synthesizer responds to the ID command, retrying if necessary
            synt.check_status(params.ATTEMPTS)
            
            # configure the emission of the frequency synthesizer
            synt.configure(source["config"])

            time.sleep(2)

        # start camera thread if camera is configured
        if camera is not None:
            logger.info(f"Found camera key in config")
            try:
                if camera["name"] == 'Alvium_Starspec':
                    t = threads.AlviumCameraStarspec(
                        camera_config=camera,
                        flag=shutdown_flag,
                        path=camera_path,
                        status_board=status_board,
                        daemon=False,
                    )
                    t.start()
                    owned_threads.append(t)
                    logger.info(f"Thread started for camera {camera['name']}")
                elif camera["name"] in ('Alvium', 'Alvium_CSI'):
                    t = threads.AlviumCamera(
                        camera_config=camera,
                        flag=shutdown_flag,
                        path=camera_path,
                        status_board=status_board,
                        daemon=False,
                    )
                    cmd_server.register("camera.start", lambda cam=t: cam.start() if cam.ident is None else None)
                    if autostart_camera_flag:
                        t.start()
                    owned_threads.append(t)
                    logger.info(f"Thread started for camera {camera['name']}")
                elif camera["name"] == 'Sony':
                    t = threads.SonyCamera(
                        camera_config=camera,
                        flag=shutdown_flag,
                        daemon=True,
                    )
                    t.start()
                    owned_threads.append(t)
                    logger.info(f"Thread started for camera {camera['name']}")
                else:
                    logger.error(f"Unknown camera name: {camera['name']}")
                    shutdown_flag.set()

                time.sleep(2)

            except IndexError:
                shutdown_flag.set()

        # start pointing controller threads and pass configuration file
        if pointing_controller is not None:
            logger.info(f"Found pointing controller key in config")
            if pointing_controller["name"] == 'lager':
                t = threads.PointingController(
                    pointing_controller_config=pointing_controller,
                    path=working_data_directory,
                    flag=shutdown_flag,
                    status_board=status_board,
                    gnss_source=gnss_source,
                    position_config=config.get("position_source"),
                    daemon=False,
                )
                t.start()
                logger.info(f"Registering POI tracking commands for pointing controller {pointing_controller['name']} with command server...")
                cmd_server.register("gimbal.starttrack", t.start_tracking)
                cmd_server.register("gimbal.stoptrack", t.stop_tracking)
                
                GIMBAL_MODES = ("off", "lock", "follow", "mapping", "reset")
                mode_lock = threading.Lock()
                def _gimbal_mode(mode, pc_thread=t):
                    if pc_thread.pc is None or pc_thread.gimbal_link != "connected":
                        raise RuntimeError(f"gimbal not connected ({pc_thread.gimbal_link})")

                    mode = str(mode).lower()
                    if mode not in GIMBAL_MODES:
                        raise ValueError(f"mode must be one of {GIMBAL_MODES}, got '{mode}'")
                    if not mode_lock.acquire(blocking=False):
                        raise RuntimeError("a gimbal mode change is already in progress")
                    def _run():
                        try:
                            pc_thread.pc.gimbal.set_mode(mode)   # may block up to about 30 s
                        except Exception:
                            logger.exception(f"gimbal.mode {mode} failed")
                        finally:
                            mode_lock.release()
                    threading.Thread(target=_run, name="gimbal-mode", daemon=True).start()
                    return {"detail": f"switching to {mode}"}
                cmd_server.register("gimbal.mode", _gimbal_mode)


                if autostart_poi_tracking_flag:
                    t.start_tracking()
                owned_threads.append(t)
                logger.info(f"Thread started for pointing controller {pointing_controller['name']}")

                # gimbal.goto: refuses while the gimbal isn't connected, so it can be registered at once
                def _gimbal_goto(yaw, pitch, roll, pc_thread=t):
                    if pc_thread.gimbal_link != "connected":
                        raise RuntimeError(f"gimbal not connected ({pc_thread.gimbal_link})")
                    pc_thread.pc.gimbal.goto(yaw=yaw, pitch=pitch, roll=roll)
                    return {"detail": f"yaw={yaw} pitch={pitch} roll={roll}"}
                cmd_server.register("gimbal.goto", _gimbal_goto)


        # start command server thread for handling commands from remote telemetry clients
        if cmd_server is not None:
            cmd_server.start()

        while not shutdown_flag.is_set():
            time.sleep(0.2)

    except (ServiceExitError, FlagSetError) as err:
        logger.error(f"Exception occurred: {err.__class__.__name__}")
    except DiskSpaceError as e:
        logger.critical(f"Not starting: {e}")
        exit_code = 2
    except Exception as e:
        logger.exception(f"Unhandled exception occurred, shutting down: {e.__class__.__name__}: {e}")
        exit_code = 1
    finally:
        for sig in params.signal_to_catch:
            signal.signal(sig, _during_shutdown)
        shutdown_flag.set()

    logger.info("Waiting for threads to finish...")
    # one deadline for all threads, not a timeout per thread
    deadline = time.monotonic() + params.SHUTDOWN_TIMEOUT
    for thread in owned_threads:
        if not thread.is_alive():
            logger.info(f"Thread {thread.name} already finished.")
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning(f"Shutdown deadline reached, not waiting for thread {thread.name}.")
            continue
        logger.info(f"Joining thread {thread.name}...")
        thread.join(timeout=remaining)
        if thread.is_alive():
            logger.warning(f"Thread {thread.name} did not finish in time and is still alive.")
        else:
            logger.info(f"Thread {thread.name} has finished.")

    if disk_guard is not None and disk_guard.triggered.is_set():
        logger.critical("Acquisition stopped by DiskGuard: disk almost full")
        exit_code = 2

    # stop any sensor binary that its thread did not close (dead thread, join timeout, ...)
    stop_all()
    logger.info("Shutdown complete.")
    logging.shutdown()
    if any(t.is_alive() for t in owned_threads):
        os._exit(exit_code)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
