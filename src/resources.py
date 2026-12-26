#!/usr/bin/env python

import base64
import copy
import os
import signal
import sys
import traceback
import json
from collections import defaultdict
from threading import Thread, Event
from time import sleep

from kubernetes import client, watch
from kubernetes.client.rest import ApiException
from urllib3.exceptions import MaxRetryError, ProtocolError

from helpers import (CONTENT_TYPE_BASE64_BINARY, CONTENT_TYPE_TEXT,
                     WATCH_CLIENT_TIMEOUT, WATCH_SERVER_TIMEOUT, _int_from_env, execute,
                     remove_file, request, unique_filename, write_data_to_file)
from logger import get_logger
from client import _initialize_kubeclient_configuration, get_api_client
from healthz import mark_ready, register_watcher_processes, update_k8s_contact

RESOURCE_SECRET = "secret"
RESOURCE_CONFIGMAP = "configmap"

_list_namespace = defaultdict(lambda: {
    RESOURCE_SECRET: "list_namespaced_secret",
    RESOURCE_CONFIGMAP: "list_namespaced_config_map"
}, {'ALL': {
    RESOURCE_SECRET: "list_secret_for_all_namespaces",
    RESOURCE_CONFIGMAP: "list_config_map_for_all_namespaces"
}})

_read_namespace = {
    RESOURCE_SECRET: "read_namespaced_secret",
    RESOURCE_CONFIGMAP: "read_namespaced_config_map"
}

_resources_version_map = {
    RESOURCE_SECRET: {},
    RESOURCE_CONFIGMAP: {},
}
_resources_object_map = {
    RESOURCE_SECRET: {},
    RESOURCE_CONFIGMAP: {},
}
_resources_dest_folder_map = {
    RESOURCE_SECRET: {},
    RESOURCE_CONFIGMAP: {},
}

# Get logger
logger = get_logger()


def signal_handler(signum, frame):
    logger.info("Subprocess exiting gracefully")
    sys.exit(0)


signal.signal(signal.SIGTERM, signal_handler)

def prepare_payload(payload):
    """Prepare payload as dict for request."""
    try:
       payload_dict = json.loads(payload)
       return payload_dict
    except ValueError as err:
        logger.warning(f"Payload will be posted as quoted json")
        return payload

def _file_name_for_key(data_key):
    return data_key[:-4] if data_key.endswith(".url") else data_key


def _drop_still_provided_keys(old_data, *new_data):
    """
    Remove from `old_data` every key whose file is still provided by one of
    `new_data`, so that removing the other old keys keeps that file. The key may
    differ: "name" and "name.url", as well as "data" and "binaryData", end up as
    the same file.
    """
    new_files = {_file_name_for_key(key) for data in new_data for key in data or {}}
    for key in list(old_data):
        if _file_name_for_key(key) in new_files:
            old_data.pop(key)


def _get_file_data_and_name(full_filename, content, enable_5xx, content_type=CONTENT_TYPE_TEXT):
    if content_type == CONTENT_TYPE_BASE64_BINARY:
        file_data = base64.b64decode(content)
    else:
        file_data = content

    filename = _file_name_for_key(full_filename)

    if full_filename.endswith(".url"):
        if content_type == CONTENT_TYPE_BASE64_BINARY:
            file_url = file_data.decode('utf8')
            response = request(file_url, "GET", enable_5xx, file_url=True)
            file_data = response.content if response else b""
        else:
            response = request(file_data, "GET", enable_5xx, file_url=True)
            file_data = response.text if response else ""

    return filename, file_data


def folder_annotation_restricted():
    return os.getenv("FOLDER_ANNOTATION_RESTRICT", "false").lower() == "true"


def _is_within(path, folder):
    # realpath resolves "..", symlinks and a relative FOLDER before comparing.
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return os.path.commonpath([path, folder]) == folder


def _get_destination_folder(metadata, default_folder, folder_annotation, folder_per_namespace):
    """
    Returns the folder for the files of a resource, or None if the folder
    annotation points outside the allowed folder and FOLDER_ANNOTATION_RESTRICT
    is enabled.
    """
    base_folder = os.path.join(default_folder, metadata.namespace) if folder_per_namespace else default_folder
    if not (metadata.annotations and folder_annotation in metadata.annotations.keys()):
        return base_folder

    annotation_value = metadata.annotations[folder_annotation]
    # An absolute value replaces base_folder.
    dest_folder = os.path.join(base_folder, annotation_value)
    if folder_annotation_restricted() and not _is_within(dest_folder, base_folder):
        logger.error(f"Ignoring {metadata.namespace}/{metadata.name}: its folder annotation "
                     f"'{annotation_value}' points outside {base_folder}")
        return None

    logger.info(f"Found a folder override annotation, "
                f"placing the {metadata.name} in: {dest_folder}")
    return dest_folder


# HTTP statuses for which a failed API call is worth retrying. The urllib3 Retry
# on the API client only covers connection errors, not these status codes.
_TRANSIENT_API_STATUSES = frozenset({429, 502, 503, 504})


def _call_api(api_fn, *, retries=0, **kwargs):
    """
    Call a Kubernetes API function and retry it up to `retries` times on
    transient HTTP errors, waiting ERROR_THROTTLE_SLEEP seconds in between.

    Connection errors are raised immediately, because urllib3 has already
    retried them.
    """
    attempt = 0
    while True:
        try:
            return api_fn(**kwargs)
        except ApiException as e:
            if e.status not in _TRANSIENT_API_STATUSES or attempt >= retries:
                raise
            attempt += 1
            delay = _int_from_env("ERROR_THROTTLE_SLEEP", 5)
            logger.warning(f"Transient Kubernetes API error ({e.status} {e.reason}), "
                           f"retrying in {delay}s (attempt {attempt}/{retries})")
            sleep(delay)


def _iter_k8s_items(list_fn, *, limit=5, retries=0, **kwargs):
    """
    Iterate over k8s list_* results, handling pagination under the hood.
    Each page is retried on its own, see _call_api().
    """
    continue_token = None

    while True:
        resp = _call_api(list_fn, retries=retries, limit=limit, _continue=continue_token, **kwargs)

        # Yield each item from this page
        for item in resp.items:
            yield item

        # Check if there is another page
        continue_token = getattr(resp.metadata, "_continue", None)
        if not continue_token:
            break


def list_resources(label, label_value, target_folder, request_url, request_method, request_payload,
                   namespace, folder_annotation, resource, unique_filenames, script, enable_5xx,
                   ignore_already_processed, resource_name, folder_per_namespace, api_retries=0):
    _initialize_kubeclient_configuration()
    v1 = client.CoreV1Api(api_client=get_api_client())

    additional_args = {}

    if namespace != "ALL":
        additional_args['namespace'] = namespace

    logger.info(f"Performing list-based sync on {resource} resources: {additional_args}")

    resource_names = []

    if namespace != "ALL" and resource_name:
        for rn in resource_name.split(","):
            splitted_rn = list(reversed(rn.split("/")))
            if len(splitted_rn) == 3 and splitted_rn[2] != namespace:
                continue
            if len(splitted_rn) == 2 and splitted_rn[1] != resource:
                continue
            resource_names.append(splitted_rn[0])

    if namespace != "ALL" and resource_names:
        items = []
        for rn in resource_names:
            additional_args['name'] = rn
            try:
                ret = _call_api(getattr(v1, _read_namespace[resource]), retries=api_retries, **additional_args)
                items.append(ret)
            except ApiException as e:
                if e.status != 404:
                    raise e

    else:
        additional_args['label_selector'] = f"{label}={label_value}" if label_value else label

        list_fn = getattr(v1, _list_namespace[namespace][resource])
        items = _iter_k8s_items(list_fn, limit=5, retries=api_retries, **additional_args)

    files_changed = False
    exist_keys = set()

    # For all the found resources
    for item in items:
        metadata = item.metadata
        exist_keys.add(metadata.namespace + metadata.name)

        # Ignore already processed resource
        # Avoid numerous logs about useless resource processing each time the LIST loop reconnects
        if ignore_already_processed:
            if _resources_version_map[resource].get(metadata.namespace + metadata.name) == metadata.resource_version:
                logger.debug(f"Ignoring {resource} {metadata.namespace}/{metadata.name}")
                continue

            _resources_version_map[resource][metadata.namespace + metadata.name] = metadata.resource_version

        logger.debug(f"Working on {resource}: {metadata.namespace}/{metadata.name}")

        # Get the destination folder
        dest_folder = _get_destination_folder(metadata, target_folder, folder_annotation, folder_per_namespace)
        # A rejected folder annotation is treated like a removed resource.
        item_removed = dest_folder is None

        if resource == RESOURCE_CONFIGMAP:
            files_changed |= _process_config_map(dest_folder, item, resource, unique_filenames, enable_5xx,
                                                 item_removed)
        else:
            files_changed |= _process_secret(dest_folder, item, resource, unique_filenames, enable_5xx, item_removed)

    # Clear the cache that is not listed. Scope the diff to this namespace: the cache is shared across per-namespace threads, so an unscoped diff would let one thread delete another's resources. 
    resource_objects = _resources_object_map[resource].copy()
    relevant_keys = {
        key for key, item in resource_objects.items()
        if namespace == "ALL" or item.metadata.namespace == namespace
    }
    for key in relevant_keys - exist_keys:
        item = resource_objects.get(key)
        if item is None:
            continue  # another thread has already removed the key
        metadata = item.metadata

        logger.debug(f"Removing {resource}: {metadata.namespace}/{metadata.name}")

        if resource == RESOURCE_CONFIGMAP:
            files_changed |= _process_config_map(None, item, resource, unique_filenames, enable_5xx, True)
        else:
            files_changed |= _process_secret(None, item, resource, unique_filenames, enable_5xx, True)

    if script and files_changed:
        execute(script)

    if request_url and files_changed:
        request(request_url, request_method, enable_5xx, request_payload)


def _process_secret(dest_folder, secret, resource, unique_filenames, enable_5xx, is_removed=False):
    files_changed = False

    old_secret = _resources_object_map[resource].get(secret.metadata.namespace + secret.metadata.name) or copy.deepcopy(secret)
    old_dest_folder = _resources_dest_folder_map[resource].get(secret.metadata.namespace + secret.metadata.name) or dest_folder
    if old_dest_folder is None:
        return files_changed  # rejected folder annotation and nothing written before
    if is_removed:
        dest_folder = old_dest_folder
        _resources_object_map[resource].pop(secret.metadata.namespace + secret.metadata.name, None)
        _resources_dest_folder_map[resource].pop(secret.metadata.namespace + secret.metadata.name, None)
    else:
        _resources_object_map[resource][secret.metadata.namespace + secret.metadata.name] = copy.deepcopy(secret)
        _resources_dest_folder_map[resource][secret.metadata.namespace + secret.metadata.name] = dest_folder

    if secret.data is None:
        logger.warning(f"No data field in {resource}")

    if secret.data is not None:
        files_changed |= _iterate_data(
            secret.data,
            dest_folder,
            secret.metadata,
            resource,
            unique_filenames,
            CONTENT_TYPE_BASE64_BINARY,
            enable_5xx,
            is_removed)
    if old_secret.data is not None and not is_removed:
        if old_dest_folder == dest_folder:
            _drop_still_provided_keys(old_secret.data, secret.data)
        files_changed |= _iterate_data(
            old_secret.data,
            old_dest_folder,
            old_secret.metadata,
            resource,
            unique_filenames,
            CONTENT_TYPE_BASE64_BINARY,
            enable_5xx,
            True)
    return files_changed


def _process_config_map(dest_folder, config_map, resource, unique_filenames, enable_5xx, is_removed=False):
    files_changed = False

    old_config_map = _resources_object_map[resource].get(config_map.metadata.namespace + config_map.metadata.name) or copy.deepcopy(config_map)
    old_dest_folder = _resources_dest_folder_map[resource].get(config_map.metadata.namespace + config_map.metadata.name) or dest_folder
    if old_dest_folder is None:
        return files_changed  # rejected folder annotation and nothing written before
    if is_removed:
        dest_folder = old_dest_folder
        _resources_object_map[resource].pop(config_map.metadata.namespace + config_map.metadata.name, None)
        _resources_dest_folder_map[resource].pop(config_map.metadata.namespace + config_map.metadata.name, None)
    else:
        _resources_object_map[resource][config_map.metadata.namespace + config_map.metadata.name] = copy.deepcopy(config_map)
        _resources_dest_folder_map[resource][config_map.metadata.namespace + config_map.metadata.name] = dest_folder

    if config_map.data is None and config_map.binary_data is None:
        logger.warning(f"No data/binaryData field in {resource}")

    if config_map.data is not None:
        logger.debug(f"Found 'data' on {resource}")
        files_changed |= _iterate_data(
            config_map.data,
            dest_folder,
            config_map.metadata,
            resource,
            unique_filenames,
            CONTENT_TYPE_TEXT,
            enable_5xx,
            is_removed)
    if old_config_map.data is not None and not is_removed:
        if old_dest_folder == dest_folder:
            _drop_still_provided_keys(old_config_map.data, config_map.data, config_map.binary_data)
        files_changed |= _iterate_data(
            old_config_map.data,
            old_dest_folder,
            old_config_map.metadata,
            resource,
            unique_filenames,
            CONTENT_TYPE_TEXT,
            enable_5xx,
            True)
    if config_map.binary_data is not None:
        logger.debug(f"Found 'binary_data' on {resource}")
        files_changed |= _iterate_data(
            config_map.binary_data,
            dest_folder,
            config_map.metadata,
            resource,
            unique_filenames,
            CONTENT_TYPE_BASE64_BINARY,
            enable_5xx,
            is_removed)
    if old_config_map.binary_data is not None and not is_removed:
        if old_dest_folder == dest_folder:
            _drop_still_provided_keys(old_config_map.binary_data, config_map.data, config_map.binary_data)
        files_changed |= _iterate_data(
            old_config_map.binary_data,
            old_dest_folder,
            old_config_map.metadata,
            resource,
            unique_filenames,
            CONTENT_TYPE_BASE64_BINARY,
            enable_5xx,
            True)
    return files_changed


def _iterate_data(data, dest_folder, metadata, resource, unique_filenames, content_type, enable_5xx,
                  remove_files=False):
    files_changed = False
    for data_key in data.keys():
        data_content = data[data_key]
        files_changed |= _update_file(
            data_key,
            data_content,
            dest_folder,
            metadata,
            resource,
            unique_filenames,
            content_type,
            enable_5xx,
            remove_files)
    return files_changed


def _update_file(data_key, data_content, dest_folder, metadata, resource,
                 unique_filenames, content_type, enable_5xx, remove=False):
    try:
        filename, file_data = _get_file_data_and_name(data_key,
                                                      data_content,
                                                      enable_5xx,
                                                      content_type)
        if unique_filenames:
            filename = unique_filename(filename=filename,
                                       namespace=metadata.namespace,
                                       resource=resource,
                                       resource_name=metadata.name)
        if not remove:
            # A failed download yields no data. Don't empty a file that is already there.
            path = os.path.join(dest_folder, filename)
            if data_key.endswith(".url") and not file_data and os.path.isfile(path):
                logger.error(f"No data downloaded for {data_key}, keeping the existing file {path}")
                return False
            return write_data_to_file(dest_folder, filename, file_data, content_type)
        else:
            return remove_file(dest_folder, filename)
    except Exception:
        logger.exception(f"Error when updating from '%s' into '%s'", data_key, dest_folder)
        return False

def _watch_resource_iterator(label, label_value, target_folder, request_url, request_method, request_payload,
                             namespace, folder_annotation, resource, unique_filenames, script, enable_5xx,
                             ignore_already_processed, folder_per_namespace):
    _initialize_kubeclient_configuration()
    v1 = client.CoreV1Api(api_client=get_api_client())
    # Filter resources based on label and value or just label
    label_selector = f"{label}={label_value}" if label_value else label

    additional_args = {
        'label_selector': label_selector,
        'timeout_seconds': WATCH_SERVER_TIMEOUT,
        '_request_timeout': WATCH_CLIENT_TIMEOUT,
    }
    if namespace != "ALL":
        additional_args['namespace'] = namespace

    logger.debug(f"Performing watch-based sync on {resource} resources: {additional_args}")

    stream = watch.Watch().stream(getattr(v1, _list_namespace[namespace][resource]), **additional_args)

    first_event = True

    # Process events
    for event in stream:
        if first_event:
            mark_ready() # After successful initial WATCH sync
            first_event = False

        item = event['object']
        metadata = item.metadata
        event_type = event['type']

        update_k8s_contact()  # To be sure that every event received is counted as “K8s alive”

        # Ignore already processed resource
        # Avoid numerous logs about useless resource processing each time the WATCH loop reconnects
        if ignore_already_processed:
            if _resources_version_map[resource].get(metadata.namespace + metadata.name) == metadata.resource_version:
                if event_type == "ADDED" or event_type == "MODIFIED":
                    logger.debug(f"Ignoring {event_type} {resource} {metadata.namespace}/{metadata.name}")
                    continue
                elif event_type == "DELETED":
                    _resources_version_map[resource].pop(metadata.namespace + metadata.name)

            if event_type == "ADDED" or event_type == "MODIFIED":
                _resources_version_map[resource][metadata.namespace + metadata.name] = metadata.resource_version

        logger.debug(f"Working on {event_type} {resource} {metadata.namespace}/{metadata.name}")

        files_changed = False

        # Get the destination folder
        dest_folder = _get_destination_folder(metadata, target_folder, folder_annotation, folder_per_namespace)

        # A rejected folder annotation is treated like a removed resource.
        item_removed = event_type == "DELETED" or dest_folder is None
        if resource == RESOURCE_CONFIGMAP:
            files_changed |= _process_config_map(dest_folder, item, resource, unique_filenames, enable_5xx,
                                                 item_removed)
        else:
            files_changed |= _process_secret(dest_folder, item, resource, unique_filenames, enable_5xx, item_removed)

        if script and files_changed:
            execute(script)

        if request_url and files_changed:
            request(request_url, request_method, enable_5xx, request_payload)


def _watch_resource_loop(shutdown_event, mode, label, label_value, target_folder, request_url, request_method, request_payload,
                         namespace, folder_annotation, resource, unique_filenames, script, enable_5xx,
                         ignore_already_processed, resource_name, folder_per_namespace):
    _initialize_kubeclient_configuration()  # ensure k8s config in child

    while not shutdown_event.is_set():
        try:
            if mode == "SLEEP" or (namespace != 'ALL' and resource_name):
                list_resources(label, label_value, target_folder, request_url, request_method, request_payload,
                               namespace, folder_annotation, resource, unique_filenames, script, enable_5xx,
                               ignore_already_processed, resource_name, folder_per_namespace)
                # A completed LIST is proof of contact for this watcher.
                update_k8s_contact()
                sleep(int(os.getenv("SLEEP_TIME", 60)))
            else:
                _watch_resource_iterator(label, label_value, target_folder, request_url, request_method, request_payload,
                                         namespace, folder_annotation, resource, unique_filenames, script, enable_5xx,
                                         ignore_already_processed, folder_per_namespace)
                # The iterator returns once the server closes the stream after
                # WATCH_SERVER_TIMEOUT, so reaching this line proves the
                # connection ran its full course. This is the heartbeat that
                # keeps an IDLE cluster healthy -- the per-event stamp inside
                # the iterator never fires when no resources change. A stalled
                # stream never returns here, so the heartbeat ages out and
                # /healthz reports 503 (#338, #621).
                update_k8s_contact()
        except ApiException as e:
            if e.status != 500:
                logger.error(f"ApiException when calling kubernetes: {e}\n")
                sleep(int(os.getenv("ERROR_THROTTLE_SLEEP", 5)))
            else:
                raise
        except ProtocolError as e:
            logger.error(f"ProtocolError when calling kubernetes: {e}\n")
            sleep(int(os.getenv("ERROR_THROTTLE_SLEEP", 5)))
        except MaxRetryError as e:
            logger.error(f"MaxRetryError when calling kubernetes: {e}\n")
            sleep(int(os.getenv("ERROR_THROTTLE_SLEEP", 5)))
        except Exception as e:
            logger.error(f"Received unknown exception: {e}\n")
            traceback.print_exc()
            sleep(int(os.getenv("ERROR_THROTTLE_SLEEP", 5)))
    logger.info(f"Shutdown event received, stopping watcher for {namespace}/{resource}.")


def heartbeat_interval(mode, namespace, resource_name):
    """
    How often a healthy watcher is expected to report a successful Kubernetes
    contact. The liveness threshold in healthz is derived from this value.

    The predicate has to match the branch taken in _watch_resource_loop()
    exactly, not just `mode`: with RESOURCE_NAME set on a non-ALL namespace,
    WATCH also runs the list-and-sleep path and therefore reports in at
    SLEEP_TIME rather than at WATCH_SERVER_TIMEOUT. Deriving from `mode` alone
    sizes the threshold against the wrong interval and flaps as soon as
    SLEEP_TIME exceeds twice WATCH_SERVER_TIMEOUT.
    """
    if mode == "SLEEP" or (namespace != 'ALL' and resource_name):
        return int(os.getenv("SLEEP_TIME", 60))
    return int(WATCH_SERVER_TIMEOUT)


def watch_for_changes(mode, label, label_value, target_folder, request_url, request_method, request_payload,
                      current_namespace, folder_annotation, resources, unique_filenames, script, enable_5xx,
                      ignore_already_processed, resource_name, folder_per_namespace):
    shutdown_event = Event()
    processes = _start_watcher_processes(shutdown_event, current_namespace, folder_annotation, label,
                                         label_value, request_method, mode, request_payload, resources,
                                         target_folder, unique_filenames, script, request_url, enable_5xx,
                                         ignore_already_processed, resource_name, folder_per_namespace)

    procs_only = [p for p, ns, resource in processes]
    register_watcher_processes(procs_only, heartbeat_interval(mode, current_namespace, resource_name))

    while True:
        # NOTE: deliberately no update_k8s_contact() here. Stamping from this
        # loop would only prove that the loop itself is running, which is
        # always true while the container is up -- it made the liveness check
        # unfalsifiable (#621). Watchers stamp for themselves.
        died = False
        for proc, ns, resource in processes:
            if not proc.is_alive():
                logger.error(f"Process for {ns}/{resource} died")
                died = True
        if died:
            logger.fatal("At least one process died. Stopping and exiting")
            shutdown_event.set()
            for proc, ns, resource in processes:
                if proc.is_alive():
                    proc.join(timeout=5)
            # Exit with a non-zero status code to indicate an error
            sys.exit(1)

        sleep(5)


def _start_watcher_processes(shutdown_event, namespace, folder_annotation, label, label_value, request_method,
                             mode, request_payload, resources, target_folder, unique_filenames, script, request_url,
                             enable_5xx, ignore_already_processed, resource_name, folder_per_namespace):
    processes = []
    for resource in resources:
        for ns in namespace.split(','):
            proc = Thread(target=_watch_resource_loop,
                           args=(shutdown_event, mode, label, label_value, target_folder, request_url, request_method, request_payload,
                                 ns, folder_annotation, resource, unique_filenames, script, enable_5xx,
                                 ignore_already_processed, resource_name, folder_per_namespace)
                           )
            proc.daemon = True
            proc.start()
            processes.append((proc, ns, resource))


    return processes
