"""
  MQTT class using paho-mqtt

  https://github.com/eclipse/paho.mqtt.python/blob/master/src/paho/mqtt/client.py
  https://www.eclipse.org/paho/index.php?page=clients/python/index.php
  http://www.steves-internet-guide.com/mqtt-clean-sessions-example/
  http://www.steves-internet-guide.com/python-mqtt-client-changes/
  http://www.steves-internet-guide.com/mqttv5/
  https://www.hivemq.com/blog/mqtt5-essentials-part6-user-properties/
  https://cedalo.com/blog/configuring-paho-mqtt-python-client-with-examples/

  v1.0.0: initial version
  v1.0.1: add last will
  V1.1.0: 31-7-2022: Add subscribing to MQTT server
  v1.1.3: on_disconnect rc=1 (out of memory) stop program
  v1.1.4: Add test for subscribing; whether message queue is set
  V1.1.5: Fix MQTT_ERR_NOMEM
  v1.1.6: Add clean session
  v2.0.0: Parameterize clean session; remove mqtt-rate
  v3.0.0: Add MQTTv5 support & paho 2.0.0
  v4.0.0: Phase out paho 1.5.1



  LIMITATIONS
  * Only transport = TCP supported; websockets is not supported
  * Clean_session and clean-start partially implemented (not relevant for publishing clients)

  Class ReasonCodes:
  MQTT version 5.0 reason codes class.
  See ReasonCodes Names for a list of possible numeric values along with their
  names and the packets to which they apply.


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

import time
import threading
import random
import string
import socket
from typing import Optional
import paho.mqtt.client as mqtt_client
import paho.mqtt as paho_mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
from paho.mqtt.enums import MQTTProtocolVersion
from packaging.version import parse as parse_version

# Logging
import __main__
import logging
import os
script = os.path.basename(__main__.__file__)
script = os.path.splitext(script)[0]
logger = logging.getLogger(script + "." + __name__)

# TODO
# MQTT_ERR_NOMEM is not very accurate; is often similar to MQTT_ERR_CONN_LOST
# eg stopping Mosquitto server generates a MQTT_ERR_NOMEM
# However, there are cases that client freezes for ethernity after a MQTT_ERR_NOMEM
# Implement a recover? With timeout? Try to reconnect?


class MQTTClient(threading.Thread):
  def __init__(self,
               mqtt_broker: str,
               mqtt_stopper: threading.Event,
               mqtt_port: int = 1883,
               mqtt_client_id: str = "",
               mqtt_qos: int = 1,
               mqtt_cleansession: bool = True,
               mqtt_protocol: MQTTProtocolVersion = mqtt_client.MQTTv311,
               username: str = "",
               password: str = "",
               worker_threads_stopper: Optional[threading.Event] = None) -> None:

    """
    Args:
      :param str mqtt_broker: ip or dns
      :param threading.Event() mqtt_stopper: indicate to stop the mqtt thread; typically as last thread
      in main loop to flush out all mqtt messages
      :param int mqtt_port:
      :param str mqtt_client_id:
      :param int mqtt_qos: MQTT QoS 0,1,2 for publish
      :param bool mqtt_cleansession:
      :param int mqtt_protocol: MQTT protocol version
      :param str username:
      :param str password:
      :param threading.Event() worker_threads_stopper: stopper event for other worker threads;
      typically the worker threads are
             stopped in the main loop before the mqtt thread;but mqtt thread can also set this in case of failure

    Returns:
      None
    """

    logger.info(f">> paho-mqtt version = {paho_mqtt.__version__}")
    super().__init__()

    self.__mqtt_broker = mqtt_broker
    self.__mqtt_stopper = mqtt_stopper
    self.__mqtt_port = mqtt_port

    # Maintain a mqtt message count
    self.__mqtt_counter = 0

    # Generate random client id if not specified;
    # Basename ('script', from log module) and extended with 10 random characters
    if mqtt_client_id == "":
      suffix = ''.join(random.choice(string.ascii_lowercase) for _i in range(10))
      mqtt_client_id = f"{script}_{suffix}"
    self.__mqtt_client_id = mqtt_client_id
    logger.info(f"MQTT Client ID = {self.__mqtt_client_id}")

    self.__qos = mqtt_qos
    self.__mqtt_cleansession = mqtt_cleansession
    self.__mqtt_protocol = mqtt_protocol

    if worker_threads_stopper is None:
      self.__worker_threads_stopper = self.__mqtt_stopper
    else:
      self.__worker_threads_stopper = worker_threads_stopper

    paho_version = parse_version(f"{paho_mqtt.__version__}")
    if paho_version < parse_version("2.0.0"):
      logger.error(f"PAHO version {paho_version} is not supported....exit")
      self.__worker_threads_stopper.set()
      self.__mqtt_stopper.set()
      return

    # clean_session is only implemented for MQTT v3
    is_MQTTv3 = self.__mqtt_protocol in (mqtt_client.MQTTv311, mqtt_client.MQTTv31)
    self.__mqtt = mqtt_client.Client(callback_api_version=mqtt_client.CallbackAPIVersion.VERSION2,
                                     client_id=self.__mqtt_client_id,
                                     clean_session=mqtt_cleansession if is_MQTTv3 else None,
                                     protocol=self.__mqtt_protocol)

    # Indicate whether thread has started - run() has been called
    self.__run = False

    # Todo parameterize
    self.__keepalive = 600

    # MQTT client tries to force a reconnection if
    # Client remains disconnected for more than MQTT_CONNECTION_TIMEOUT seconds
    self.__MQTT_CONNECTION_TIMEOUT = 60

    # Callback functions
    self.__mqtt.on_connect = self.__on_connect
    self.__mqtt.on_disconnect = self.__on_disconnect
    self.__mqtt.on_message = self.__on_message

    # Uncomment if needed for debugging
#    self.__mqtt.on_publish = self.__on_publish
#    self.__mqtt.on_log = self.__on_log

    self.__mqtt.on_subscribe = self.__on_subscribe
    self.__mqtt.on_unsubscribe = self.__on_unsubscribe

    # Not yet implemented
    # self.__mqtt.on_unsubscribe = self.__on_unsubscribe

    # Managed via __set_connected_flag()
    # Keeps track of connected status
    self.__connected_flag = False

    # Keep track how long client is disconnected
    # When threshold is exceeded, try to recover
    # In some cases, a MQTT_ERR_NOMEM is not recovered automatically
    self.__disconnect_start_time = int(time.time())

    self.__mqtt.username_pw_set(username, password)

    # status topic & message
    self.__status_topic = None
    self.__status_payload = None
    self.__status_retain = None

    # Trigger to clients/threads to indicate that message is received and stored in queue
    self.__message_trigger = None

    # Queue to store received subscribed messages
    self.__subscribed_queue = None

    # list of subscribed topics
    self.__list_of_subscribed_topics = []

  def __del__(self):
    logger.debug(f">>")
    logger.info(f"Shutting down MQTT Client... {self.__mqtt_counter} MQTT messages have been published")

  def __is_mqtt_server_alive(self) -> bool:
    """
      Test if there is connectivity with the MQTT broker

    Returns:
      return: connectivity status (True, False)
      rtype: bool
    """
    logger.debug(f">>")

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
      # Format: s.connect((HOST, PORT))
      s.connect((f"{self.__mqtt_broker}", int(self.__mqtt_port)))
      s.shutdown(socket.SHUT_RDWR)
      logger.debug(f"Connectivity to MQTT broker {self.__mqtt_broker} at port {self.__mqtt_port} available")
      return True
    except Exception as e:
      logger.info(f"Connectivity to MQTT broker {self.__mqtt_broker} at port {self.__mqtt_port} "
                  f"not yet available; Exception {e}")
      return False

  def __set_connected_flag(self, flag:bool=True) -> None:
    """
      Set connected status flag
      and in case of a disconnect, log the time when disconnect occurs.
    """
    logger.debug(f">> flag={flag}; current __connected_flag={self.__connected_flag}")

    # if flag == False and __connected_flag == True; start trigger
    if not flag and self.__connected_flag:
      self.__disconnect_start_time = int(time.time())
      logger.debug("Disconnect TIMER started")

    self.__connected_flag = flag
    return None

  def __is_disconnect_timeout(self) -> bool:
    """
    Test if disconnected AND disconnect timer has timed out
    :return: true when disconnect timer has timed out
    """
    if not self.__connected_flag:
      disconnect_time = int(time.time()) - self.__disconnect_start_time
      logger.debug(f"Disconnect TIMER = {disconnect_time}")
      if disconnect_time > self.__MQTT_CONNECTION_TIMEOUT:
        return True

    return False

  # def __on_connect(self, _client, userdata, flags, rc, _properties=None):
  def __on_connect(self, _client, _userdata, _flags, _reason_code, _properties) -> None:
    """
    Callback: when the client receives a CONNACK response from the broker.

    Args:
      :param ? _client: the client instance for this callback
      :param ? _userdata: the private user data as set in Client()
      :param dict _flags: response flags sent by the broker
      :param ? _reason_code: the connection result
      :param _properties: The MQTT v5.0 properties received from the broker.  A
              list of Properties class instances.

    Returns:
      None
    """
    logger.debug(f">>")

    if _reason_code.is_failure:
      logger.error(f"userdata={_userdata}; flags={_flags}; reason code={_reason_code}, {_reason_code.getName()}")
      self.__set_connected_flag(False)

    elif _reason_code == 0:
      logger.debug(f"Connected: userdata={_userdata}; flags={_flags}; reason code={_reason_code}")
      self.__set_connected_flag(True)
      self.__set_status()

      # Re-subscribe, in case connection was lost
      for topic in self.__list_of_subscribed_topics:
        logger.debug(f"Resubscribe topic: {topic}")
        self.__mqtt.subscribe(topic, self.__qos)

    return None

  # def __on_disconnect(self, _client, userdata, rc, _properties=None):
  def __on_disconnect(self, _client, _userdata, _disconnect_flags, _reason_code, _properties=None) -> None:
    """
    Callback: called when the client disconnects from the broker.

    Args:
      :param ? _client: the client instance for this callback
      :param ? _userdata: the private user data as set in Client()
      :param ? _disconnect_flags
      :param ? _reason_code: the disconnection result
      :param _properties: The MQTT v5.0 properties received from the broker.  A
              list of Properties class instances.

    Returns:
      None
    """

    if _reason_code.is_failure:
      logger.warning(f"Unexpected disconnect, userdata = {_userdata}; "
                     f"flags = {_disconnect_flags}; reason code = {_reason_code}")

    elif _reason_code == 0:
      logger.debug(f"Disconnected: userdata = {_userdata}; flags = {_disconnect_flags}; reason code = {_reason_code}")

    self.__set_connected_flag(False)
    return None

  def __on_message(self, _client, _userdata, _message) -> None:
    """
    :param _client:
    :param _userdata:
    :param _message: Queue()
    :return:
    """
    logger.debug(f">> message = {_message.topic}  {_message.payload}")

    self.__subscribed_queue.put(_message)

    # set event that message has been received
    if self.__message_trigger is not None:
      self.__message_trigger.set()

    return None

  def __on_publish(self, _client, _userdata, _mid, _reason_code, properties) -> None:
    """
    Callback: when a message that was to be sent using the publish() call has completed transmission to the broker.

    Args:
      :param ? _client: the client instance for this callback
      :param ? _userdata: the private user data as set in Client()
      :param ? _mid: matches the mid-variable returned from the corresponding publish()

    Returns:
      None
    """

    if _reason_code.is_failure:
      logger.warning(f"Publish error: userdata = {_userdata}; mid = {_mid}; "
                     f"reason code = {_reason_code} {_reason_code.getName()}")

    elif _reason_code == 0:
      logger.debug(f"Publish successful: userdata = {_userdata}; mid = {_mid}; "
                   f"reason code = {_reason_code} {_reason_code.getName()}")

    return None

  def __on_subscribe(self, _client, _userdata, _mid: int, _reason_code_list, _properties=None) -> None:
    """
    :param _client: The client instance for this callback
    :param _userdata: The private user data as set in Client() or userdata_set()
    :param _mid: Matches the mid-variable returned from the corresponding subscribe() call.
    :param _reason_code_list: The MQTT v5.0 reason codes received from the broker for each
                        subscription.  A list of ReasonCodes instances.
    :param _properties: The MQTT v5.0 properties received from the broker.  A
                      list of Properties class instances.
    :return:
    """

    for rc in _reason_code_list:
      if rc.is_failure:
        logger.warning(f"Subscription rejected: {rc} (code: {rc.value})")
      else:
        logger.debug(f"Subscribed with QoS: {rc.value}")

    return None

  def __on_unsubscribe(self, _client, _userdata, _mid, _reason_code_list, _properties=None) -> None:
    """
    :param _client:
    :param _userdata:
    :param _mid:
    :param _reason_code_list:
    :param _properties: The MQTT v5.0 properties received from the broker.  A
           list of Properties class instances.
    :return:
    """

    for rc in _reason_code_list:
      if rc.is_failure:
        logger.warning(f"Unsubscribing {_mid} rejected: {rc}; code: {rc.value}")
      else:
        logger.debug(f"Unsubscribed {_mid}")

    return None

  def __on_log(self, _client, _userdata, _level, _buf) -> None:
    """
    Callback: when the client has log information.

    Args:
      :param ? _client:
      :param ? _userdata:
      :param ? _level: severity of the message
      :param ? _buf: message

    Returns:
      None
    """
    logger.debug(f"obj={_client}; level={_level}; buf={_buf}")
    return None

  def __set_status(self) -> None:
    """
    Publish MQTT status message
    :return: None
    """
    logger.debug(">>")

    if self.__status_topic is not None:
      self.do_publish(self.__status_topic, self.__status_payload, self.__status_retain)

    return None

  def set_status(self, topic: str, payload: str = "", retain: bool = False) -> None:
    """
    Set status
    Will store status & resend on a reconnect

    :param str topic:
    :param str payload:
    :param bool retain:
    :return: None
    """
    logger.debug(">>")
    self.__status_topic = topic
    self.__status_payload = payload
    self.__status_retain = retain
    self.__set_status()

    return None

  def will_set(self, topic: str, payload: str = "", qos: int = 1, retain: bool = False) -> None:
    """
    Set last will/testament
    It is advised to call before self.run() is called

    :param str topic:
    :param str payload:
    :param int qos:
    :param bool retain:
    :return: None
    """
    logger.debug(f">>")

    # Indicate whether thread has started - run() has been called
    # If you call will_set() after connecting or starting the client loop (run(), connect(), loop_start(), etc.),
    # the CONNECT packet has already been sent to the broker,
    # meaning your Last Will will not be registered for the current session.
    if self.__run:
      logger.error(f"Last Will/testament is set after run() is called. Not advised per documentation")

    self.__mqtt.will_set(topic, payload, qos, retain)

    return None

  def do_publish(self, topic: str, message: str, retain: bool = False) -> None:
    """
    Publish topic & message to MQTT broker

    Args:publish(topic, payload=None, qos=0, retain=False)
      :param str topic: MQTT topic
      :param str message: MQTT message
      :param bool retain: retained flag MQTT message

    Returns:
      None
    """
    logger.debug(f">> TOPIC={topic}; MESSAGE={message}")

    try:
      mqttmessageinfo = self.__mqtt.publish(topic=topic, payload=message, qos=self.__qos, retain=retain)
      self.__mqtt_counter += 1

      if mqttmessageinfo.rc != mqtt_client.MQTT_ERR_SUCCESS:
        logger.warning(f"MQTT publish was not successful, rc = {mqttmessageinfo.rc}: "
                       f"{mqtt_client.error_string(mqttmessageinfo.rc)}")
    except ValueError:
      logger.warning("")

    return None

  def set_message_trigger(self, subscribed_queue, trigger=None) -> None:
    """
    Call before subscribing
    The received messages are stored in a queue
    If a message is received, trigger event will be set

    :param subscribed_queue: Queue() - as received by on_message (topic, payload,..)
    :param trigger: threading.Event(); OPTIONAL: to indicate that message has been received
    :return:
    """

    self.__message_trigger = trigger
    self.__subscribed_queue = subscribed_queue

    # Re-subscribe, in case connection was lost
    for topic in self.__list_of_subscribed_topics:
      logger.debug(f"Resubscribe topic: {topic}")
      self.__mqtt.subscribe(topic, self.__qos)

    return None

  def subscribe(self, topic) -> None:
    logger.debug(f">> topic = {topic}")

    # Add to subscribed topic to queue (for resubscribing when reconnecting)
    self.__list_of_subscribed_topics.append(topic)

    if self.__subscribed_queue is None:
      logger.error(f"Subscription message queue has not been set --> call set_message_trigger")
      return None

    # Subscribing will not work if client is not connected
    # Wait till there is a connection
    # Todo....not required....just store in list, will be subscribe in on_connect()
    # while not self.__connected_flag and not self.__mqtt_stopper.is_set():
    #  logger.warning(f"No connection with MQTT Broker; cannot subscribe...wait for connection")
    #  time.sleep(0.1)

    self.__mqtt.subscribe(topic, self.__qos)
    return None

  def unsubscribe(self, topic) -> None:
    """
    Unsubscribe topic
    Use exactly same topic as with subscribe, otherwise topic will not be removed
    from buffer used to restore subscriptions during a reconnect

    :param topic:
    :return:
    """
    logger.debug(f">> topic = {topic}")
    self.__mqtt.unsubscribe(topic)

    try:
      self.__list_of_subscribed_topics.remove(topic)
    except ValueError:
      logger.warning(f"MQTT client was not subscribed to topic '{topic}'; "
                     f"did you use exact same topic as when subscribing?")
    return None

  def run(self) -> None:
    logger.info(f"Broker = {self.__mqtt_broker}>>")

    # Wait till there is network connectivity to MQTT broker
    # Start with a small delay and incrementally (+20%) make larger
    delay = 0.1
    while not self.__is_mqtt_server_alive():
      time.sleep(delay)
      delay = delay * 1.2

      # Timeout after 60min
      if delay > 3600:
        logger.error(f"No internet connection - EXIT")
        self.__mqtt_stopper.set()
        self.__worker_threads_stopper.set()
        return None

    try:
      # Indicate whether thread has started - run() has been called
      self.__run = True

      # Options functions to be called before connecting
      # Set queue to unlimited (=65535)
      self.__mqtt.max_queued_messages_set(0)
      self.__mqtt.reconnect_delay_set(min_delay=1, max_delay=360)

      # clean_session is only implemented for MQTT v3
      if self.__mqtt_protocol in (mqtt_client.MQTTv311, mqtt_client.MQTTv31):
        self.__mqtt.connect_async(host=self.__mqtt_broker,
                                  port=self.__mqtt_port,
                                  keepalive=self.__keepalive)

      elif self.__mqtt_protocol == mqtt_client.MQTTv5:
        properties = Properties(PacketTypes.CONNECT)

        if self.__mqtt_cleansession:
          # Equivalent to v3 clean_session=True: discard old session, expire immediately on disconnect
          clean_start = True
          properties.SessionExpiryInterval = 0
        else:
          # Equivalent to v3 clean_session=False: resume session, never expire on disconnect
          clean_start = False
          # properties.SessionExpiryInterval = 0xFFFFFFFF  # Or a finite value in seconds (e.g., 3600)
          properties.SessionExpiryInterval = 3600  # Or a finite value in seconds (e.g., 3600)

        self.__mqtt.connect_async(host=self.__mqtt_broker,
                                  port=self.__mqtt_port,
                                  keepalive=self.__keepalive,
                                  clean_start=clean_start,
                                  properties=None)
      else:
        logger.error(f"Unknown MQTT protocol version {self.__mqtt_protocol}....exit")
        self.__worker_threads_stopper.set()
        self.__mqtt_stopper.set()

    except Exception as e:
      logger.exception(f"Exception {format(e)}")
      self.__mqtt.disconnect()
      self.__mqtt_stopper.set()
      self.__worker_threads_stopper.set()
      return None

    else:
      logger.info(f"Start mqtt loop...")
      self.__mqtt.loop_start()

    # Start infinite loop which sends queued messages every second
    while not self.__mqtt_stopper.is_set():
      # Todo: reconnect stuff needed?

      # Check connection status
      # If disconnected time exceeds threshold
      # then reconnect
      #if not self.__connected_flag:
        #disconnect_time = int(time.time()) - self.__disconnect_start_time
        #logger.debug(f"Disconnect TIMER = {disconnect_time}")
        #if disconnect_time > self.__MQTT_CONNECTION_TIMEOUT:

      # test if disconnected and disconnect timer has timed out
      if self.__is_disconnect_timeout():
        try:
          self.__mqtt.reconnect()
        except Exception as e:
          logger.exception(f"Exception {format(e)}")

          # reconnect failed....reset disconnect time, and retry after self.__MQTT_CONNECTION_TIMEOUT
          self.__disconnect_start_time = int(time.time())

      time.sleep(0.1)

    # Close mqtt broker
    logger.debug(f"Close down MQTT client & connection to broker")
    self.__mqtt.loop_stop()
    self.__mqtt.disconnect()
    self.__mqtt_stopper.set()
    self.__worker_threads_stopper.set()

    logger.info(f"Shutting down MQTT Client... {self.__mqtt_counter} MQTT messages have been published")

    logger.info(f"<<")
    return None
