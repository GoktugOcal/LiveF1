# Standard Library Imports
from urllib.parse import urljoin
from typing import List, Dict
from time import time
import functools

# Third-Party Library Imports
# (No third-party libraries imported in this file)

# Internal Project Imports
from ..adapters import livetimingF1_getdata
from ..adapters.jolpicaf1_adapter import jolpica_client
from ..adapters.functions import (
    fetch_livetiming_session_index,
    fetch_livetiming_season_index,
    fetch_jolpica_season_races_list,
    livetiming_session_in_season_index,
    jolpica_find_race_for_meeting,
    jolpica_session_available_on_race,
)
from ..utils import helper
from ..utils.logger import logger, progress, Timer, format_duration, format_count
import logging
from ..data_processing.etl import *
from ..data_processing.jolpica_etl import parse_constructor_standings, parse_driver_standings
from ..data_processing.data_models import *
from ..data_processing.silver_functions import *
from ..utils.constants import (
    TOPICS_MAP,
    SILVER_SESSION_TABLES,
    TABLE_GENERATION_FUNCTIONS,
    TABLE_REQUIREMENTS,
    TABLE_OPTIONAL_REQUIREMENTS,
    TABLE_DESCRIPTIONS,
)
from ..utils.exceptions import *
from ..data_processing.lakes import DataLake
from ..data_processing.backends import configured_backend, validate_backend, get_silver_functions, check_backend_frame
from ..data_processing.analysis_tables import ANALYSIS_SILVER_TABLES, ANALYSIS_GOLD_TABLES
from .driver import Driver, _jolpica_driver_dict

from multiprocessing import Pool
from functools import partial
import multiprocessing
from itertools import repeat


class Session:
    """
    Represents a Formula 1 session, containing methods to retrieve live timing data and process it.

    Attributes
    ----------
    season : :class:`~Season`
        The season the session belongs to.
    year : :class:`int`
        The year of the session.
    meeting : :class:`~Meeting`
        The meeting the session is part of.
    key : :class:`int`
        Unique identifier for the session.
    name : :class:`str`
        Name of the session.
    type : :class:`str`
        Type of the session (e.g., practice, qualifying, race).
    number : :class:`int`
        The session number.
    startdate : :class:`str`
        Start date and time of the session.
    enddate : :class:`str`
        End date and time of the session.
    gmtoffset : :class:`str`
        GMT offset for the session's timing.
    path : :class:`dict`
        Path information for accessing session data.
    loaded : :class:`bool`
        Indicates whether the session data has been loaded.
    dataframe_backend : :class:`str`
        DataFrame library of every table in the session's data lake (bronze, silver
        and gold): ``"pandas"`` (default) or ``"polars"``. Set with
        ``livef1.configure(dataframe_backend=...)``; fixed once the session builds its
        first table.
    """
    
    def __init__(
        self,
        season: "Season" = None,
        year: int = None,
        meeting: "Meeting" = None,
        key: int = None,
        name: str = None,
        type: str = None,
        number: int = None,
        startdate: str = None,
        enddate: str = None,
        gmtoffset: str = None,
        path: Dict = None,
        loaded: bool = False,
        is_livetiming_available: bool | None = None,
        is_jolpica_available: bool | None = None,
        **kwargs
    ):
        self._dataframe_backend = None  # None until the first table is built -> follows livef1.configure()
        self.season = season
        self.loaded = loaded
        self.number = number
        self.data_lake = DataLake(self)
        self.etl_parser = livef1SessionETL(session=self)  # Create an ETL parser for the session.
        # Silver Data
        for attr in SILVER_SESSION_TABLES:
            setattr(self, attr, None)
        # Default analysis tables (silver and gold), set once generated
        for attr in list(ANALYSIS_SILVER_TABLES) + list(ANALYSIS_GOLD_TABLES):
            setattr(self, attr, None)

        # Iterate over the kwargs and set them as attributes of the instance
        for key, value in locals().items():
            if value: 
                setattr(self, key.lower(), value)  # Set instance attributes based on provided parameters.

        # Build the full path for accessing session data if path attribute exists.
        if hasattr(self, "path"):
            self.full_path = helper.build_session_endpoint(self.path)

        # Check if the session is available in Livetiming and Jolpica
        if self.season is None or self.meeting is None:
            self.is_livetiming_available = False
            self.is_jolpica_available = False
        else:
            self.is_livetiming_available = livetiming_session_in_season_index(getattr(self.season, "livetiming_data", None), self.meeting.name, self.name, self.type, self.number)
            if not getattr(self.season, "is_jolpica_available", False):
                self.is_jolpica_available = False
            else:
                race = jolpica_find_race_for_meeting(
                    getattr(self.season, "jolpica_data", None), self.meeting.name
                )
                self.is_jolpica_available = jolpica_session_available_on_race(
                    race, self.name, self.type, self.number
                )

    @property
    def dataframe_backend(self):
        """
        DataFrame library of the session's tables (bronze, silver, gold): ``"pandas"`` or ``"polars"``.

        Follows ``livef1.configure(dataframe_backend=...)`` until the session builds its
        first table, then stays fixed.
        """
        return self._dataframe_backend if self._dataframe_backend is not None else configured_backend()

    def _pin_dataframe_backend(self):
        """Fix the backend once the session starts building tables, so all of them share one format."""
        if self._dataframe_backend is None:
            self._dataframe_backend = validate_backend(configured_backend())
        return self._dataframe_backend

    def _check_if_livetiming_available(self):
        """
        True if this session appears under the meeting in Livetiming season ``Index.json``.
        """
        if self.meeting is None or not getattr(self.meeting, "name", None):
            self.is_livetiming_available = False
            return False
        if not getattr(self, "name", None):
            self.is_livetiming_available = False
            return False
        year = self.season.year if self.season is not None else getattr(self, "year", None)
        if year is None:
            self.is_livetiming_available = False
            return False
        data, ok = fetch_livetiming_season_index(year)
        self.is_livetiming_available = ok and livetiming_session_in_season_index(
            data, self.meeting.name, self.name, self.type, self.number
        )
        return self.is_livetiming_available

    def _check_if_jolpica_available(self):
        """
        True if Jolpica exposes session-type fields for this session on the meeting's race row.
        """
        if self.meeting is None or not getattr(self.meeting, "name", None):
            self.is_jolpica_available = False
            return False
        year = self.season.year if self.season is not None else getattr(self, "year", None)
        if year is None:
            self.is_jolpica_available = False
            return False
        races, ok = fetch_jolpica_season_races_list(year)
        if not ok:
            self.is_jolpica_available = False
            return False
        race = jolpica_find_race_for_meeting(races, self.meeting.name)
        if race is None:
            self.is_jolpica_available = False
            return False
        self.is_jolpica_available = jolpica_session_available_on_race(
            race, self.name, self.type, self.number
        )
        return self.is_jolpica_available

    def _load_default_silver_tables(self):
        silver_functions = get_silver_functions(self._pin_dataframe_backend())
        for table_name in SILVER_SESSION_TABLES:
            self.create_silver_table(
                table_name,
                TABLE_REQUIREMENTS[table_name],
                include_session=True,
                optional_source_tables=TABLE_OPTIONAL_REQUIREMENTS.get(table_name, []),
            )(getattr(silver_functions, TABLE_GENERATION_FUNCTIONS[table_name]))
        self._register_analysis_tables("silver", ANALYSIS_SILVER_TABLES)

    def _load_default_gold_tables(self):
        self._register_analysis_tables("gold", ANALYSIS_GOLD_TABLES)

    def _register_analysis_tables(self, level, tables):
        """
        Register the default analysis tables of ``level`` (see
        :mod:`livef1.data_processing.analysis_tables`).

        They are pandas-only: with the polars backend they are not registered. A table
        already registered under the same name (for example your own) is kept.
        """
        if self._pin_dataframe_backend() != "pandas":
            logger.debug(f"Default {level} analysis tables are only available with the pandas backend. Skipping.")
            return
        create = self.create_silver_table if level == "silver" else self.create_gold_table
        for table_name, (function, sources, optional_sources, include_session) in tables.items():
            if table_name in self.data_lake.metadata:
                continue
            create(
                table_name,
                sources,
                include_session=include_session,
                optional_source_tables=optional_sources,
            )(function)

    def _load_circuit_data(self):
        try:
            circuit = self.meeting.circuit
            circuit.load_circuit_data()
            if self._pin_dataframe_backend() == "polars":
                from ..data_processing.bronze_polars import build_track_regions
                track_regions = build_track_regions(circuit._raw_circuit_data)
            else:
                track_regions = circuit.track_regions
            self.data_lake.create_bronze_table(table_name="track_regions", raw_data=circuit._raw_circuit_data, parsed_data=track_regions)
        except:
            logger.debug(f"Circuit data not available for session: {self.meeting.name}: {self.name}. Skipping.")

    def has_data(self) -> bool:
        """
        True if live timing has published the session's data path and it can be read.

        Needs an F1 account. The path is the one known when the session was loaded, so
        call :func:`livef1.get_session` again to check a session that had none.
        """
        from ..schedule import _has_data
        return _has_data(getattr(self, "full_path", None))

    def load_session_data(self):
        """
        Load the session data.

        This method loads the session data by fetching the topic names and drivers.
        """
        # Upcoming sessions are listed before they have a data path
        if self.is_livetiming_available and hasattr(self, "full_path"): self.get_topic_names()
        if self.is_jolpica_available or self.is_livetiming_available: self._load_drivers()
        if self.is_jolpica_available:
            if not hasattr(self, "driverStandings"):
                try:
                    self._load_driver_standings()
                except Exception as e:
                    logger.debug(f"Driver standings not available for session: {self.meeting.name}: {self.name}")
            if not hasattr(self, "constructorStandings"):
                try:
                    self._load_constructor_standings()
                except Exception as e:
                    logger.debug(f"Constructor standings not available for session: {self.meeting.name}: {self.name}")

    def get_topic_names(self):
        """
        Retrieve information about available data topics for the session.

        This method fetches details about the available data topics for the session 
        from the live timing feed and enriches the data with descriptions and keys 
        from a predefined `TOPICS_MAP`.

        Returns
        -------
        :class:`dict`
            A dictionary containing information about available data topics. Each key 
            represents a topic, and its value is another dictionary with the following keys:
            - `description` (str): A description of the topic.
            - `key` (str): A unique key identifying the topic.
            - Other metadata provided by the live timing feed.

        Notes
        -----
        - The data is fetched from a URL formed by appending `"Index.json"` to the session's 
        `full_path`.
        - The fetched data is enriched with additional information from the `TOPICS_MAP` 
        dictionary.
        - The `topic_names_info` attribute is set to the resulting dictionary for later use.

        Examples
        -------------
        The returned dictionary would be:

        .. code-block:: json

            {
                "Topic1": {
                    "KeyFramePath": "Topic1.json",
                    "StreamPath": "Topic1.jsonStream"
                    "description": "Description for Topic1",
                    "key": "T1"
                },
                "Topic2": {
                    "KeyFramePath": "Topic2.json",
                    "StreamPath": "Topic2.jsonStream"
                    "description": "Description for Topic2",
                    "key": "T2"
                }
            }

        """
        logger.debug(f"Getting topic names for the session: {self.meeting.name}: {self.name}")
        if not hasattr(self, "full_path"):
            raise livef1Exception(
                f"Live timing has not published data for {self.meeting.name}: {self.name} yet."
            )
        data, ok = fetch_livetiming_session_index(self.full_path)
        if not ok:
            raise livef1Exception(
                f"Livetiming session index unavailable for path {self.full_path!r}."
            )
        self.topic_names_info = data["Feeds"]
        for topic in self.topic_names_info:
            self.topic_names_info[topic]["description"] = TOPICS_MAP[topic]["description"]
            self.topic_names_info[topic]["key"] = TOPICS_MAP[topic]["key"]
            self.topic_names_info[topic]["default_is_stream"] = TOPICS_MAP[topic]["default_is_stream"]

        return self.topic_names_info

    def print_topic_names(self):
        """livetimingF1_getdata(
        urljoin(session.full_path, session.topic_names_info[dataName][dataType]),
        stream=stream
    )

        This method prints the key and description for each topic available in 
        the `topic_names_info` attribute. If the `topic_names_info` attribute is not 
        already populated, it fetches the data using the `get_topic_names` method.

        Notes
        -----
        - The method assumes the `topic_names_info` attribute is a dictionary 
        where each key represents a topic, and its value is another dictionary
        containing `key` and `description`.
        - The `get_topic_names` method is called if `topic_names_info` is not 
        already populated.

        Examples
        -------------
        The output would be:

        .. code-block::

            T1 : 
                Description for topic 1
            T2 : 
                Description for topic 2

        """
        if not hasattr(self, "topic_names_info"):
            self.get_topic_names()

        
        logger.debug(f"Printing topic names and descriptions for the session: {self.meeting.name}: {self.name}")
        for topic in self.topic_names_info:
            print(self.topic_names_info[topic]["key"], ": \n\t", self.topic_names_info[topic]["description"])

    def _load_drivers(self):
        """
        Load the driver list for the session.
        """
        logger.debug("Fetching drivers.")
        self.drivers = {}

        if self.is_livetiming_available and hasattr(self, "full_path"):
            data_livetiming = livetimingF1_getdata(
                urljoin(self.full_path, self.topic_names_info["DriverList"]["KeyFramePath"]),
                stream=False
            )
        else: data_livetiming = {}

        if self.is_jolpica_available:
            drivers_jolpica = jolpica_client.query().season(self.season.year).round(self.meeting.round).get_drivers(limit=100).data.drivers
            data_jolpica = {}
            for driver in drivers_jolpica:
                if driver.permanent_number is not None:
                    data_jolpica[driver.permanent_number] = _jolpica_driver_dict(driver.to_dict())
                else:
                    data_jolpica[driver.driver_id] = _jolpica_driver_dict(driver.to_dict())
        else: data_jolpica = {}

        data = {}
        for driver_no in set(data_livetiming.keys()) | set(data_jolpica.keys()):
            data[driver_no] = {**data_livetiming.get(driver_no, {}), **data_jolpica.get(driver_no, {})}

        for key, driver_info in data.items():
            driver = Driver(session=self, **driver_info)
            # TODO: Use the loaded drivers from the season instead of creating new ones.
            # driver = self.meeting.season.drivers[driver_info["permanentNumber"] or driver_info["driverId"]]
            if driver.RacingNumber is not None:
                self.drivers[driver.RacingNumber] = driver
            else:
                self.drivers[driver.id] = driver


    def get_driver(self, identifier: str) -> Driver:
        """
        Get a specific driver by their number, name, or short name.

        Parameters
        ----------
        identifier : str
            The driver's racing number, full name, or short name.

        Returns
        -------
        Driver
            The Driver object for the specified identifier, or None if not found.
        """
        for driver in self.drivers.values():
            try:
                if (
                    str(driver.RacingNumber) == identifier or
                    driver.FirstName.lower() == identifier.lower() or
                    driver.LastName.lower() == identifier.lower() or
                    driver.Tla.lower() == identifier.lower()
                ):
                    return driver
            except:
                pass
        return None

    def load_data(
        self,
        dataNames,
        parallel: bool = False,
        dataType: str = "StreamPath",
    ):
        """
        Retrieve and parse data from feeds, either sequentially or in parallel.

        Parameters
        ----------
        dataNames : Union[str, List[str]]
            Single data name or list of data names to retrieve
        parallel : bool, optional
            Whether to load data in parallel (True) or sequentially (False), by default True
        dataType : str, optional
            The type of the data to fetch, by default "StreamPath"
        stream : bool, optional
            Whether to fetch as stream, by default True

        Returns
        -------
        Union[BasicResult, dict]
            If single data name provided: BasicResult object with parsed data
            If multiple data names: Dictionary mapping names to BasicResult objects

        Notes
        -----
        - For parallel loading, uses multiprocessing Pool with (CPU count - 1) processes
        - Saves all loaded data to bronze lake before returning
        - Returns same format as input: single result for str input, dict for list input
        """
        # Ensure topic names are loaded
        if not hasattr(self, "topic_names_info"):
            self.get_topic_names()

        # Handle single data name case
        single_input = len(dataNames) == 1
        validated_names = dataNames

        results = {}
        names = [name for name, _ in validated_names]
        with Timer() as total:
            if parallel and len(validated_names) > 1:
                # Parallel loading
                logger.info(f"Downloading {_count(len(names), 'topic')} in parallel: {', '.join(names)}")
                n_processes = max(1, multiprocessing.cpu_count() - 1)
                with Pool(processes=n_processes) as pool:
                    loaded_results = pool.starmap(
                        load_single_data,
                        zip(
                            np.asarray(validated_names)[:,0],
                            repeat(self),
                            np.asarray(validated_names)[:,1]))
                    results = {name: {"data": data, "parsed_data": parsed_data} for name, data, parsed_data in loaded_results}
                bar_shown = False
            else:
                # Sequential loading. While generate() builds tables, a topic a
                # table fetches on its own is logged at DEBUG, without a second bar.
                building = getattr(self, "_building_tables", False)
                with progress(len(validated_names), "Downloading", unit="topic", show=not building) as bar:
                    bar_shown = bar.enabled
                    for name, stream in validated_names:
                        bar.step(name)
                        with Timer() as t:
                            name, data, parsed_data = load_single_data(name, self, stream)
                        results[name] = {"data": data, "parsed_data": parsed_data}
                        records = _row_count(parsed_data)
                        # With a bar (or a summary line to follow) per-topic lines are detail.
                        level = logging.DEBUG if bar_shown or building or len(validated_names) > 1 else logging.INFO
                        logger.log(
                            level,
                            f"Downloaded '{name}': {format_count(records)} records in {format_duration(t.seconds)}",
                            extra={"event": "topic_loaded", "topic": name, "rows": records, "duration_ms": t.ms},
                        )
                        bar.advance()
        if (len(validated_names) > 1 or bar_shown) and not getattr(self, "_building_tables", False):
            logger.info(
                f"Downloaded {_count(len(names), 'topic')} in {format_duration(total.seconds)}: {', '.join(names)}",
                extra={"event": "topics_loaded", "topics": names, "duration_ms": total.ms},
            )

        # Save all results to bronze lake
        for name, result in results.items():
            self.data_lake.create_bronze_table(table_name=name, raw_data=result["data"], parsed_data=result["parsed_data"])
            logger.debug(f"'{name}' has been saved to the bronze lake.")

        # Return single result or dict based on input type
        if single_input:
            return self.data_lake.get(level="bronze", table_name=validated_names[0][0])
        return {name: self.data_lake.get(level="bronze", table_name=name)
               for name, stream in validated_names}

    def get_table(
        self,
        dataNames,
        level = "bronze",
        parallel: bool = False,
        force: bool = False
    ):
        if isinstance(dataNames, str):
            return self.get(
                dataNames,
                level=level,
                parallel= parallel,
                force = force)

        elif isinstance(dataNames, list):
            res = self.get(
                dataNames,
                level=level,
                parallel= parallel,
                force = force
                )
            return {name:table for name, table in res.items()}
        else: return None

    def get_data(
        self,
        dataNames,
        level = "bronze",
        parallel: bool = False,
        force: bool = False
    ):
        if isinstance(dataNames, str):
            return self.get(
                dataNames,
                level=level,
                parallel= parallel,
                force = force).df

        elif isinstance(dataNames, list):
            res = self.get(
                dataNames,
                level=level,
                parallel= parallel,
                force = force
                )
            return {name:table.df for name, table in res.items()}
        else: return None

    def get(
        self,
        dataNames,
        level = "bronze",
        parallel: bool = False,
        force: bool = False
    ):
        """
        Retrieve one or multiple data topics from cache or load them, with optional parallel processing.

        Parameters
        ----------
        data_names : Union[str, List[str]]
            Single data topic name or list of data topic names to retrieve
        parallel : bool, optional
            Whether to use parallel processing when fetching multiple topics.
            Defaults to False.
        force : bool, optional
            Whether to force download data even if it exists in cache.
            Defaults to False.

        Returns
        -------
        Union[BasicResult, Dict[str, BasicResult]]
            If a single topic is requested, returns its BasicResult object.
            If multiple topics are requested, returns a dictionary mapping 
            topic names to their BasicResult objects.

        Examples
        --------
        # Get single topic
        >>> telemetry = session.get_data("CarData.z")
        
        # Get multiple topics in parallel (default)
        >>> data = session.get_data(["CarData.z", "Position.z", "SessionStatus"])
        
        # Get multiple topics sequentially
        >>> data = session.get_data(["CarData.z", "Position.z"], parallel=False)
        
        # Force download data even if cached
        >>> data = session.get_data("CarData.z", force=True)

        Notes
        -----
        - Automatically handles both single and multiple data requests
        - Checks cache (data lake) before loading new data unless force=True
        - Uses parallel processing for multiple topics when parallel=True
        - Returns same format as input: single result for str input, dict for list input
        """

        if level == "bronze":
            # Ensure topic names are loaded
            if not hasattr(self, "topic_names_info"):
                self.get_topic_names()
            
            # Handle single data name case
            single_input = isinstance(dataNames, str)
            dataNames = [dataNames] if single_input else dataNames
            
            # Validate all data names
            validated_names = [self.check_data_name(name) for name in dataNames]
            
            # Check cache and identify topics to load
            to_load = []
            results = {}
            
            for name in validated_names:
                if not force and name in self.data_lake.metadata:
                    logger.debug(f"'{name}' found in lake, using cached version")
                    results[name] = self.data_lake.get(level="bronze", table_name=name)
                else:
                    logger.debug(f"'{name}' not found in lake, loading from livetiming.")
                    stream = self.topic_names_info[name]["default_is_stream"]
                    to_load.append((name, stream))
            
            if to_load:
                # Load new data using load_data with parallel option
                loaded_results = self.load_data(
                    dataNames=to_load,
                    parallel=parallel and len(to_load) > 1
                )
                
                if isinstance(loaded_results, dict):
                    results.update(loaded_results)
                else:
                    # Handle single result case
                    results[to_load[0][0]] = loaded_results
            
            # Return single result if single input, otherwise return dictionary
            return results[validated_names[0]] if single_input else results
        
        else:
            # Handle single data name case
            single_input = isinstance(dataNames, str)
            dataNames = [dataNames] if single_input else dataNames

            results = {}
            for name in dataNames:
                if name in self.data_lake.metadata:
                    if self.data_lake.metadata[name]["generated"]:
                        logger.debug(f"'{name}' has been created and generated.")
                        results[name] = self.data_lake.get(level=level, table_name=name)
                    else:
                        logger.debug(f"'{name}' has been created but not generated yet. It is being generated...")
                        self.data_lake.get(level=level, table_name=name).generate_table()
                        results[name] = self.data_lake.get(level=level, table_name=name)
            
            return results[dataNames[0]] if single_input else results

    def check_data_name(self, dataName: str):
        """
        Validate and return the correct data name.

        This method checks if the provided data name exists in the `topic_names_info` attribute. 
        If it does, it returns the corresponding topic name.

        Parameters
        ----------
        dataName : :class:`str`
            The name of the data topic to validate.

        Returns
        -------
        :class:`str`
            The validated data name.

        Notes
        -----
        - The method ensures that the provided data name exists in the `topic_names_info` attribute.
        - If the data name is found, it returns the corresponding topic name.
        """
        if not hasattr(self,"topic_names_info"):
            self.get_topic_names()

        for topic in self.topic_names_info:
            if (self.topic_names_info[topic]["key"].lower() == dataName.lower()) or (topic.lower() == dataName.lower()):
                dataName = topic
                return dataName
        
        return dataName

    def _identify_data_level(self, dataName):

        corrected_data_name = self.check_data_name(dataName)
        if corrected_data_name: return "bronze"
        else:
            for table_name, info in self.data_lake.metadata.items():
                if dataName == table_name: return info["table_type"]
        
        return None

    def get_laps(self):
        """
        Retrieve the laps data.

        This method returns the laps data if it has been generated. If not, it logs an 
        informational message indicating that the laps table is not generated yet.

        Returns
        -------
        :class:`~Laps` or None
            The laps data if available, otherwise None.

        Notes
        -----
        - The method checks if the `laps` attribute is populated.
        - If the `laps` attribute is not populated, it logs an informational message.
        """
        if self.laps is not None:
            return self.laps
        else:
            logger.info("Laps table is not generated yet. Use .generate() to load required data and generate silver tables.")
            return None

    def get_car_telemetry(self):
        """
        Retrieve the car telemetry data.

        This method returns the car telemetry data if it has been generated. If not, it logs an 
        informational message indicating that the car telemetry table is not generated yet.

        Returns
        -------
        :class:`~CarTelemetry` or None
            The car telemetry data if available, otherwise None.

        Notes
        -----
        - The method checks if the `carTelemetry` attribute is populated.
        - If the `carTelemetry` attribute is not populated, it logs an informational message.
        """
        if self.carTelemetry is not None:
            return self.carTelemetry
        else:
            logger.info("Car Telemetry table is not generated yet. Use .generate() to load required data and generate silver tables.")
            return None

    def get_lap_telemetry(self, pairs):
        """
        Car telemetry of the given laps.

        Parameters
        ----------
        pairs : iterable of (driver_no, lap_no) or pandas.DataFrame
            Laps to select, as ``(DriverNo, LapNo)`` tuples or a DataFrame with
            ``DriverNo`` and ``LapNo`` columns (for example ``session.FastestLaps``).
            Driver numbers match as strings and lap numbers as numbers.

        Returns
        -------
        pandas.DataFrame or None
            Rows of ``carTelemetry`` for those laps, or None if ``carTelemetry`` is
            not generated yet.

        Examples
        --------
        >>> session.generate(gold=True, tables=["FastestLaps"])
        >>> tel = session.get_lap_telemetry(session.FastestLaps.head(2))
        >>> tel = session.get_lap_telemetry([("1", 12), ("16", 14)])
        """
        car_telemetry = self.get_car_telemetry()
        if car_telemetry is None:
            return None
        from ..analysis import select_lap_telemetry
        return select_lap_telemetry(car_telemetry, pairs)

    def _get_first_datetime(self):
        pos_df = self.get_data("Position.z")
        car_df = self.get_data("CarData.z")
        if self.dataframe_backend == "polars":
            from ..data_processing.bronze_polars import first_datetime
            return first_datetime(car_df, pos_df)
        first_date = np.amax(
            [
                (helper.to_datetime(car_df["Utc"]) - pd.to_timedelta(car_df["timestamp"])).max(),
                (helper.to_datetime(pos_df["Utc"]) - pd.to_timedelta(pos_df["timestamp"])).max()
            ]
        )
        return first_date
    
    def _get_session_start_datetime(self):
        # return pd.to_timedelta(self.get_data(dataNames="SessionStatus").set_index("status").loc["Started"].timestamp[0])
        sess_data = self.get_data("Session_Data")
        if self.dataframe_backend == "polars":
            from ..data_processing.bronze_polars import session_start_datetime
            return session_start_datetime(sess_data)
        first_date = helper.to_datetime(sess_data[sess_data["SessionStatus"] == "Started"].Utc).tolist()[0]
        return first_date

    def generate(self, silver=True, gold=False, tables=None):
        started = time()
        logger.info(
            f"Generating tables for {self._label()}",
            extra={"event": "generate_started", "session": self._label()},
        )

        # All tables of the session (bronze, silver, gold) share one dataframe backend
        self._pin_dataframe_backend()

        self._load_circuit_data()

        try:
            self.load_session_results()
        except Exception as e:
            logger.warning(f"Failed to load session results: {e}")

        required_data = set(["CarData.z", "Position.z", "SessionStatus"])
        silver_tables_to_generate = []
        gold_tables_to_generate = []

        # Gold tables may depend on default silver tables; register them whenever
        # either level is requested so dependency expansion can resolve them.
        if silver or gold:
            self._load_default_silver_tables()
        if gold:
            self._load_default_gold_tables()

        seeds = []
        if silver:
            for table_name, info in self.data_lake.metadata.items():
                if info["table_type"] == "silver" and (tables is None or table_name in tables):
                    seeds.append(self.data_lake.get("silver", table_name))
        if gold:
            for table_name, info in self.data_lake.metadata.items():
                if info["table_type"] == "gold" and (tables is None or table_name in tables):
                    seeds.append(self.data_lake.get("gold", table_name))

        closure = self.data_lake._expand_table_dependencies(seeds)
        for table in closure:
            required_data.update(set(table.source_tables["bronze"]))

        silver_in_closure = [
            t for t in closure
            if self.data_lake.metadata[t.table_name]["table_type"] == "silver"
        ]
        gold_in_closure = [
            t for t in closure
            if self.data_lake.metadata[t.table_name]["table_type"] == "gold"
        ]
        silver_tables_to_generate = self.data_lake._topo_sort_tables(silver_in_closure)
        gold_tables_to_generate = self.data_lake._topo_sort_tables(gold_in_closure)

        # Topics read outside the table sources: SessionData by
        # _get_session_start_datetime, PitStopSeries by the laps table. Fetching
        # them with the others gives one download step instead of extra ones later.
        if not hasattr(self, "topic_names_info"):
            self.get_topic_names()
        available = self.topic_names_info or {}
        if "SessionData" in available:
            required_data.add("SessionData")
        if "PitStopSeries" in available and any(t.table_name == "laps" for t in silver_tables_to_generate):
            required_data.add("PitStopSeries")

        logger.debug(f"Topics needed: {', '.join(sorted(required_data))}")
        self.get_data(sorted(required_data), parallel=False)

        self.first_datetime = self._get_first_datetime()
        self.session_start_datetime = self._get_session_start_datetime()

        if not self.data_lake._check_circular_dependencies():
            logger.error("Circular dependencies detected. Please check your table dependencies.")
            return

        to_build = [("silver", t) for t in silver_tables_to_generate] + [("gold", t) for t in gold_tables_to_generate]
        built = {"silver": [], "gold": []}
        failed = {"silver": [], "gold": []}
        seconds = {"silver": 0.0, "gold": 0.0}
        # Topics a table fetches on its own while building are logged at DEBUG.
        self._building_tables = True
        try:
            with progress(len(to_build), "Building tables", unit="table") as bar:
                for level, table in to_build:
                    table_name = table.table_name
                    bar.step(table_name)
                    timer = Timer()
                    try:
                        with timer:
                            table.generate_table()
                            result = self.get_data(dataNames=table_name, level=level)
                            setattr(self, table_name, result)
                        rows = _row_count(getattr(result, "df", result))
                        built[level].append(table_name)
                        logger.debug(
                            f"Built {level} table '{table_name}': {format_count(rows)} rows in {format_duration(timer.seconds)}",
                            extra={"event": "table_generated", "layer": level, "table": table_name,
                                   "rows": rows, "duration_ms": timer.ms},
                        )
                    except Exception as e:
                        failed[level].append(table_name)
                        _log_table_failure(level, table_name, e, timer)
                    seconds[level] += timer.seconds
                    bar.advance()
        finally:
            self._building_tables = False

        for level in ("silver", "gold"):
            n_built, n_failed = len(built[level]), len(failed[level])
            if not n_built and not n_failed:
                continue
            summary = f"{level.capitalize()}: {_count(n_built, 'table')} in {format_duration(seconds[level])}"
            if n_failed:
                summary += f", {n_failed} failed ({', '.join(failed[level])})"
            logger.log(
                logging.WARNING if n_failed else logging.INFO,
                summary,
                extra={"event": "tables_generated", "layer": level, "tables": built[level],
                       "failed": failed[level], "duration_ms": int(round(seconds[level] * 1000))},
            )

        names = built["silver"] + built["gold"]
        if names:
            listed = names if len(names) <= 8 else names[:6]
            shown = ", ".join(f"session.{name}" for name in listed)
            if len(listed) < len(names):
                shown += f" (+{len(names) - len(listed)} more)"
            done = (f"Done in {format_duration(time() - started)}. Built {_count(len(names), 'table')}: {shown}. "
                    "session.catalog() lists all tables.")
        else:
            done = f"Done in {format_duration(time() - started)}. No tables were built."
        logger.info(
            done,
            extra={"event": "generate_finished", "session": self._label(), "tables": names,
                   "failed": failed["silver"] + failed["gold"],
                   "duration_ms": int(round((time() - started) * 1000))},
        )

    def catalog(self):
        """
        Every table of the session, built or not, as a pandas DataFrame.

        Lists the topics downloaded so far (bronze), the silver and gold tables
        (yours and the default ones, including those that ``generate()`` has not
        built yet), and the results loaded with the session.

        Returns
        -------
        pandas.DataFrame
            One row per table: ``Table``, ``Layer`` (bronze, silver, gold, results),
            ``Built``, ``Rows``, ``Columns``, ``Sources``, ``Access`` (how to get it,
            e.g. ``session.FastestLaps``) and ``Description``.

        Examples
        --------
        >>> session.generate(gold=True)
        >>> session.catalog()
        >>> session.catalog().query("Layer == 'gold' and Built")
        """
        rows = []

        def add(name, layer, built, data, sources, callback=None):
            n_rows = n_cols = None
            if built and data is not None:
                n_rows = _row_count(data)
                columns = getattr(data, "columns", None)
                n_cols = len(columns) if columns is not None else None
            description = TABLE_DESCRIPTIONS.get(name)
            if description is None and layer == "bronze":
                description = TOPICS_MAP.get(name, {}).get("description")
            if description is None and callback is not None and callback.__doc__:
                description = callback.__doc__.strip().splitlines()[0]
            rows.append({
                "Table": name,
                "Layer": layer,
                "Built": bool(built),
                "Rows": n_rows,
                "Columns": n_cols,
                "Sources": ", ".join(sources),
                "Access": f'session.get_data("{name}")' if layer == "bronze" else f"session.{name}",
                "Description": description or "",
            })

        registered = set(self.data_lake.metadata)
        for layer in ("bronze", "silver", "gold"):
            for name, info in self.data_lake.metadata.items():
                if info["table_type"] != layer:
                    continue
                table = self.data_lake.get(layer, name)
                sources = list(getattr(table, "sources", None) or [])
                sources += [f"{src} (optional)" for src in getattr(table, "optional_sources", None) or []]
                built = True if layer == "bronze" else info["generated"]
                add(name, layer, built, getattr(table, "df", None), sources, getattr(table, "callback", None))

            # Default tables generate() can build that are not registered yet
            if layer == "silver":
                defaults = {name: TABLE_REQUIREMENTS[name] for name in SILVER_SESSION_TABLES}
                if self.dataframe_backend == "pandas":
                    defaults.update({name: entry[1] for name, entry in ANALYSIS_SILVER_TABLES.items()})
            elif layer == "gold":
                defaults = {}
                if self.dataframe_backend == "pandas":
                    defaults = {name: entry[1] for name, entry in ANALYSIS_GOLD_TABLES.items()}
            else:
                defaults = {}
            for name, sources in defaults.items():
                if name not in registered:
                    add(name, layer, False, None, list(sources))

        for name in ("sessionResults", "startingGrid", "driverStandings", "constructorStandings"):
            data = getattr(self, name, None)
            if data is not None and hasattr(data, "columns"):
                add(name, "results", True, data, [])

        return pd.DataFrame(rows, columns=["Table", "Layer", "Built", "Rows", "Columns", "Sources", "Access", "Description"]).astype(
            {"Rows": "Int64", "Columns": "Int64"}
        )

    def _label(self):
        """``"2024 Saudi Arabian Grand Prix · Race"`` for log lines."""
        year = getattr(getattr(self, "season", None), "year", None)
        meeting = getattr(getattr(self, "meeting", None), "name", None)
        parts = " ".join(str(p) for p in (year, meeting) if p)
        return f"{parts} · {self.name}" if parts else str(self.name)


    def _create_table(self, level, table_name, source_tables, include_session=False, optional_source_tables=None):
        """
        Decorator factory that creates a SilverTable or GoldTable instance
        
        Args:
            table_name: Name for the table
            source_tables: List of required source table names
            optional_source_tables: Source tables that may be missing; the
                callback receives ``None`` for each one that cannot be resolved.

        Source tables reach the callback in the session's dataframe backend, and the
        callback must return a DataFrame of that backend (no conversion is done).
        
        Returns:
            Decorator function that will register the callback for table generation
        """
        import inspect

        source_tables = list(source_tables) if source_tables else []
        optional_source_tables = list(optional_source_tables) if optional_source_tables else []
        optional_set = set(optional_source_tables)

        if include_session:
            param_table = ["_session"] + source_tables + optional_source_tables
        else:
            param_table = source_tables + optional_source_tables
        
       
        if level == "silver":
            source_dict = {
                "bronze" : [],
                "silver" : [],
                "unknown" : []
            }

        elif level == "gold":
            source_dict = {
                "bronze" : [],
                "silver" : [],
                "gold" : [],
                "unknown" : []
            }
        
        def decorator(callback_func):

            # Inspect the function signature to get parameter names
            sig = inspect.signature(callback_func)
            param_names = list(sig.parameters.keys())
            
            # Create mapping from source tables to parameter names
            if len(param_names) != len(param_table):
                raise ValueError(f"Function {callback_func.__name__} has {len(param_names)} parameters, but {len(param_table)} source tables were specified.\nRequired parameters: {param_table}")
            param_mapping = dict(zip(param_table, param_names))

            # # Check if the table is a topic name and if it is, add it to the source_dict
            # for table, param_name in param_mapping.items():
            #     if table == "_session": continue
            #     else:
            #         table_level = self._identify_data_level(table)
            #         print(table, "-", table_level)
            #         if table_level: source_dict[table_level].append(table)
            #         else:
            #             # source_dict["unknown"].append(table)
            #             # logger.info(f"The table name you provided '{table}' is not loaded yet, it is expected to be loaded in the future. PLEASE MAKE SURE IT IS GOING TO BE CREATED.")
            #             raise TopicNotFoundError(f"The table name you provided '{table}' is not a topic name.\nIf it is a table name from another level, SOURCE TABLES FROM ANOTHER LEVELS ARE NOT SUPPORTED YET.\nPlease call the table by `session.get_data('{table}')` inside the callback you are decorating.")

            # source_objs = [] # TODO: Add sources from different levels

            @functools.wraps(callback_func)
            def wrapped_callback(*args, **kwargs):
                # Get the source tables from bronze lake
                source_data = {}
                for table, param_name in param_mapping.items():
                    if table == "_session": 
                        source_data[param_name] = self
                    else:
                        if table in optional_set and not self.data_lake._is_resolvable_source(table):
                            source_data[param_name] = None
                            continue

                        # TODO: Add sources from different levels
                        table_level = self.data_lake._identify_table_level(table)
                        # source_dict[table_level].append(table)
                        if table_level == None:
                            if table in optional_set:
                                source_data[param_name] = None
                                continue
                            raise TopicNotFoundError(f"The topic name you provided '{table}' is not included in any level.")
                        elif table_level == "bronze":
                            topic_name = self.check_data_name(table)
                        else: topic_name = table

                        # table_level = "bronze"
                        # topic_name = self.check_data_name(table)

                        temp_table = self.get_table(topic_name, level=table_level)
                        source_data[param_name] = temp_table.df
                        # source_objs.append(temp_table) # TODO: Add sources from different levels

                # Call the original function with source data as parameters
                result = callback_func(**source_data)
                check_backend_frame(result, self.dataframe_backend, table_name)
                return result
            
            # if include_session:
            #     source_dict["bronze"].append("_session")

            if level == "silver":
                # Create a new SilverTable instance
                new_table = SilverTable(
                    table_name=table_name,
                    sources=source_tables,
                    optional_sources=optional_source_tables,
                )
                new_table.callback = wrapped_callback
            
            elif level == "gold":
                new_table = GoldTable(
                    table_name=table_name,
                    sources=source_tables,
                    optional_sources=optional_source_tables,
                )
                new_table.callback = wrapped_callback

            # Store the table in the selected lake
            self.data_lake.put(level=level, table_name=table_name, table=new_table)
            
            # Return the original function for documentation purposes
            return callback_func
        
        logger.debug(f"Registered {level} table '{table_name}'.")

        return decorator

    def create_silver_table(self, table_name, source_tables, include_session=False, optional_source_tables=None):

        return self._create_table(
            level = "silver",
            table_name = table_name,
            source_tables = source_tables,
            include_session = include_session,
            optional_source_tables = optional_source_tables,
            )
        
    def create_gold_table(self, table_name, source_tables, include_session=False, optional_source_tables=None):
        
        return self._create_table(
            level = "gold",
            table_name = table_name,
            source_tables = source_tables,
            include_session = include_session,
            optional_source_tables = optional_source_tables,
            )
    
    def load_session_results(self):
        """
        Retrieve the session results.
        """
        meeting_keys = helper.get_circuit_keys()

        season = self.season.year
        meeting_key = self.meeting.key
        circuit_identifier = meeting_keys.set_index("gp_name")["key"].to_dict()[self.meeting.name]
        session_type = self.name.lower()

        if "practice" in session_type:
            target_url = f"https://www.formula1.com/en/results/{season}/races/{meeting_key}/{circuit_identifier}/{session_type.replace(' ','/')}"

        elif "qualifying" in session_type:
            target_url = f"https://www.formula1.com/en/results/{season}/races/{meeting_key}/{circuit_identifier}/{session_type.replace(' ','-')}"

        elif "race" in session_type:
            target_url = f"https://www.formula1.com/en/results/{season}/races/{meeting_key}/{circuit_identifier}/{session_type}-result"
        
        elif "sprint" in session_type:
            target_url = f"https://www.formula1.com/en/results/{season}/races/{meeting_key}/{circuit_identifier}/{session_type}-results"

        self.sessionResults = helper.scrape_f1_results(target_url)
        logger.debug(f"Session results have been loaded and saved to 'session.sessionResults'.")

        if session_type == "race":
            target_url = f"https://www.formula1.com/en/results/{season}/races/{meeting_key}/{circuit_identifier}/starting-grid"
            self.startingGrid = helper.scrape_f1_results(target_url)
            logger.debug("Starting grid has been loaded and saved to 'session.startingGrid'.")
        elif session_type == "sprint":
            target_url = f"https://www.formula1.com/en/results/{season}/races/{meeting_key}/{circuit_identifier}/sprint-grid"
            self.startingGrid = helper.scrape_f1_results(target_url)
            logger.debug("Starting grid has been loaded and saved to 'session.startingGrid'.")

    def _load_driver_standings(self):
        driver_standings = jolpica_client.query().season(self.season.year).round(self.meeting.round).get_driver_standings(limit=100).data.standings_lists[0].to_dict()["DriverStandings"]
        self.driverStandings = parse_driver_standings(self.meeting.season, driver_standings)
        logger.debug(f"Driver standings have been loaded and saved to 'session.driverStandings'.")

    def _load_constructor_standings(self):
        rows = jolpica_client.query().season(self.season.year).round(self.meeting.round).get_constructor_standings(limit=100).data.standings_lists[0].to_dict()["ConstructorStandings"]
        self.constructorStandings = parse_constructor_standings(self.meeting.season, rows)
        logger.debug("Constructor standings have been loaded and saved to 'session.constructorStandings'.")

def load_single_data(dataName, session, stream):

    if stream: dataType = "StreamPath"
    else: dataType = "KeyFramePath"

    logger.debug(f"Fetching data : '{dataName}'")
    start = time()
    data = livetimingF1_getdata(
        urljoin(session.full_path, session.topic_names_info[dataName][dataType]),
        stream=stream
    )
    logger.debug(f"Fetched '{dataName}' in {round(time() - start,3)} seconds")
    # Parse the retrieved data using the ETL parser and return the result.
    start = time()
    parsed_data = list(session.etl_parser.unified_parse(dataName, data))

    logger.debug(f"Parsed '{dataName}' in {round(time() - start,3)} seconds")

    return dataName, data, parsed_data

def _count(n, noun):
    """``_count(1, "table")`` -> ``"1 table"``, ``_count(3, "table")`` -> ``"3 tables"``."""
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _row_count(data):
    try:
        return len(data)
    except TypeError:
        return 0


def _log_table_failure(level, table_name, exc, timer=None):
    """One error line; the traceback only at DEBUG level."""
    message = f"Could not build {level} table '{table_name}': {type(exc).__name__}: {exc}"
    extra = {"event": "table_failed", "layer": level, "table": table_name,
             "error": type(exc).__name__, "duration_ms": timer.ms if timer is not None else None}
    if logger.isEnabledFor(logging.DEBUG):
        logger.error(message, exc_info=exc, extra=extra)
    else:
        logger.error(message + ' (log_level="DEBUG" shows the traceback)', extra=extra)
