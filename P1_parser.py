"""
  Parses P1 telegrams to MQTT messages
  Select MQTT messages based on dsmr50.py
  Queue MQTT messages

        This program is free software: you can redistribute it and/or modify
        it under the terms of the GNU General Public License as published by
        the Free Software Foundation, either version 3 of the License, or
        (at your option) any later version.

        This program is distributed in the hope that it will be useful,
        but WITHOUT ANY WARRANTY; without even the implied warranty of
        MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
        GNU General Public License for more details.

        You should have received a copy of the GNU General Public License
        along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""

import threading
import copy
import re
import time
import json
import math

import config as cfg
import dsmr50 as dsmr

# Logging
import __main__
import logging
import os
script = os.path.basename(__main__.__file__)
script = os.path.splitext(script)[0]
logger = logging.getLogger(script + "." + __name__)


class ParseTelegrams(threading.Thread):
  """
  """

  def __init__(self, trigger, stopper, mqtt, telegram) -> None:
    """
    Args:
      :param threading.Event() trigger: signals that new telegram is available
      :param threading.Event() stopper: stops thread
      :param mqtt.mqttclient() mqtt: reference to mqtt worker
      :param list() telegram: dsmr telegram
    """
    logger.debug(">>")
    super().__init__()
    self.__trigger = trigger
    self.__stopper = stopper
    self.__telegram = telegram
    self.__mqtt = mqtt
    self.__prev_ts = 0

    assert cfg.MQTT_MAXRATE > 0, "MQTT_MAXRATE outside range 1...3600"
    assert cfg.MQTT_MAXRATE <= 7200, "MQTT_MAXRATE outside range 1...7200"

    self.__min_ts_interval = int(3600 / cfg.MQTT_MAXRATE)

    # number of MQTT messages published
    self.__nrof_published_mqtt_messages = 0

    # logger.debug(f"NROF = {self.__nroftopics}")
    logger.debug("<<")
    return

  def __del__(self) -> None:
    logger.debug(">>")
    return None

  def __publish_telegram(self, listofjsondicts) -> None:
    """
    Publishes dictionaries to MQTT after preparing their payloads.

    Three dictionaries are expected to be included in the listofjsondicts,
    identified by key:value pair "topic:dictionary name" (defined in dsmr50.py):
    * system
    * el
    * gas

    Each dictionary is expected to contain a key "topic" to determine the MQTT
    destination.
    Each dictionary is expected to contain a key "timestamp".

    The Key "topic" & value is removed before serialization so it is not
    included in the published payload.

    Dictionaries that contain no publishable data after mandatory metadata fields are excluded.

    Args:
      listofjsondicts (list[dict[str, Any]]): Dictionaries containing a
        topic entry and payload data to publish.

    Returns:
      No value is returned.
    """

    logger.debug(f"Publishing listofjsondicts {listofjsondicts}")

    # publish the dictionaries per topic
    for d in listofjsondicts:
      topic = d["topic"]

      # remove topic:value pair, otherwise it will be packed in the mqtt json
      d.pop("topic")

      # There is always a timestamp key:value
      # There should be at least one other key:value pair.
      if len(d) > 1:
        logger.debug(f"LEN {len(d)}")
        topic = cfg.MQTT_TOPIC_PREFIX + "/" + topic

        # make resilient against double forward slashes in topic
        topic = topic.replace('//', '/')
        message = json.dumps(d, sort_keys=True, separators=(',', ':'))

        self.__mqtt.do_publish(topic, message, retain=False)
    return None

  def __decode_telegram_element(self, obis_code: str, element: str, ts: int, listofjsondicts) -> None:
    """
    Decodes a DSMR telegram element into an MQTT-ready dictionary structure.

    Uses the DSMR definition associated with the supplied OBIS code to extract,
    convert, scale, and normalize a value from a telegram element. The decoded value
    is written under the configured MQTT tag in the dictionary matching the
    configured MQTT topic. If no dictionary exists for that topic, a new one is
    created with the provided timestamp before the decoded value is added.

    Args:
      obis_code (str): OBIS code used to select the DSMR parsing and conversion
        definition.
      element (str): Raw telegram element containing the value to decode.
      ts (int): Timestamp assigned to a newly created topic dictionary.
      listofjsondicts (list[dict[str, Any]]): Mutable collection of MQTT topic
        dictionaries updated with the decoded value.

    Returns:
      Always returns None.

    Raises:
      None.
    """
    try:
      # Extract result from telegram element, based on dsmr definition
      # Cast result to type defined in dsmr50
      # .....this is normally "dangerous", as you can define any python function....but it is hardcoded
      # in dsmr50.py file, which should be read-only for regular users
      cast = dsmr.definition[obis_code][dsmr.DATATYPE]
      dsmr_data = re.match(dsmr.definition[obis_code][dsmr.REGEX], element).group(1)

      # multiplication factor for data, eg to convert kW to W
      multiply = dsmr.definition[obis_code][dsmr.MULTIPLICATION]

      # dict & json pair
      # tag:data
      # If type is string, there is no multiplication factor
      if cast != "str":
        data = eval(cast)(dsmr_data) * eval(cast)(multiply)

        if cast == "float":
          data = round(data, 3)

      else:
        data = eval(cast)(dsmr_data)

      # validate value for zero, compare data == 0 (but with margins, as it is a float)
      if math.isclose(float(data), 0, rel_tol=1e-4) and int(dsmr.definition[obis_code][dsmr.ZERO_ALLOWED]) == 0:
        logger.error(f"ERROR ERROR: value is zero and not allowed for obis code {obis_code}; IGNORE")
        return None

      # dict & json pair
      # tag:data
      tag = str(dsmr.definition[obis_code][dsmr.MQTT_TAG])

      # MQTT topic
      topic = str(dsmr.definition[obis_code][dsmr.MQTT_TOPIC])

      # If topic does not exist yet, create & initialize dictionary for this topic;
      # Add tag:data pairs; which will be converted to mqtt json later on.
      # Add dictionary to list
      if not any(dictionary['topic'] == topic for dictionary in listofjsondicts):
        dict_element = {"topic": topic, "timestamp": ts}
        listofjsondicts.append(dict_element)

      for dictionary in listofjsondicts:
        if dictionary['topic'] == topic:
            dictionary[tag] = data

    except KeyError:
      logger.debug(f"Exception: dsmr.definition does not contain a definition for obis code {obis_code}, "
                   f"while it is in the received telegram.")
      pass

    except Exception as e:
      logger.debug(f"Unknown Exception {e} for obis code = {obis_code}")
      pass

    return None

  def __decode_telegrams(self, telegram) -> None:
    """
    Decode a telegram into publishable message payloads and publish them when the
    configured transmission interval allows processing.

    The telegram is processed element by element. Each element is inspected for an
    OBIS-style identifier, decoded into an output payload, and collected for
    publication. Elements that cannot be parsed are ignored so that headers,
    checksums, empty lines, or unsupported lines do not stop processing.

    A listofjsondicts is created, identified by key:value pair "topic:dictionary name":
    * system
    * el
    * gas

    Args:
      telegram (Iterable[str]): Telegram lines or elements to decode.

    Returns:
      Always returns None.

    Raises:
      This method does not intentionally raise exceptions for malformed telegram
      elements.
    """
    logger.debug(f">>")

    # list of dictionaries of mqtt messages which will be converted to json format
    listofjsondicts = list()

    # epoch time stamp
    ts = int(time.time())

    # Calculate time in seconds between between previous mqtt transmission and current
    # If time between previous mqtt message and now is large enough, send
    # mqtt message and store current timestamp
    if (ts - self.__prev_ts) > self.__min_ts_interval:
      self.__prev_ts = ts

      # add this virtual entry in the dsmr telegram
      self.__nrof_published_mqtt_messages += 1
      line = f"0-0:0.0.0({self.__nrof_published_mqtt_messages})"
      telegram.append(line)

      logger.debug(f"{line} !!TELEGRAM!!: {telegram}")

      for element in telegram:
        try:
          # Extract the obis code (eg "1-0:1.8.1") of the element
          # and use this as index for dsmr.definition
          obis_code = re.match(r"(\d{0,3}-\d{0,3}:\d{0,3}\.\d{0,3}\.\d{0,3}).*", element).group(1)
          self.__decode_telegram_element(obis_code, element, ts, listofjsondicts)

        except AttributeError:
          # To handle empty lines or lines not matching dsmr definitions (checksum, header, empty line)
          logger.debug(f"Exception NoneType for element: {element}, empty line or not matching dsmr definition")
          pass

        except Exception as e:
          # To handle empty lines or lines not matching dsmr definitions (checksum, header, empty line)
          logger.debug(f"Exception {e} for element {element}")
          pass

      logger.debug(f"DICT = {listofjsondicts}")

      self.__publish_telegram(listofjsondicts)
    else:
      logger.debug(f"Telegram is skipped; time elapsed since last MQTT message = {(ts - self.__prev_ts)}")

    return None

  def run(self) -> None:
    logger.debug(">>")

    while not self.__stopper.is_set():
      # block till event is set, but implement timeout to allow stopper
      self.__trigger.wait(timeout=1)
      if self.__trigger.is_set():
        # Make copy of the telegram, for further parsing
        telegram = copy.deepcopy(self.__telegram)

        # Clear telegram list for next capture by ReadSerial class
        self.__telegram.clear()

        # Clear trigger, serial can continue
        self.__trigger.clear()

        self.__decode_telegrams(telegram)

    logger.debug("<<")
    return None
