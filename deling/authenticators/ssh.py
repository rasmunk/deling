# Copyright (C) 2024  rasmunk
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin St, Fifth Floor, Boston, MA  02110-1301  USA

import os
import socket
import base64
import logging
from ssh2.session import Session
from ssh2.session import (
    LIBSSH2_HOSTKEY_TYPE_RSA,
    LIBSSH2_HOSTKEY_TYPE_ECDSA_256,
    LIBSSH2_HOSTKEY_TYPE_ECDSA_384,
    LIBSSH2_HOSTKEY_TYPE_ECDSA_521,
    LIBSSH2_HOSTKEY_TYPE_ED25519,
)
from ssh2.knownhost import (
    LIBSSH2_KNOWNHOST_KEY_SSHRSA,
    LIBSSH2_KNOWNHOST_KEY_ECDSA_256,
    LIBSSH2_KNOWNHOST_KEY_ECDSA_384,
    LIBSSH2_KNOWNHOST_KEY_ECDSA_521,
    LIBSSH2_KNOWNHOST_KEY_ED25519,
    LIBSSH2_KNOWNHOST_TYPE_PLAIN,
    LIBSSH2_KNOWNHOST_TYPE_SHA1,
    LIBSSH2_KNOWNHOST_KEYENC_BASE64,
    LIBSSH2_KNOWNHOST_KEYENC_RAW,
)
from deling.utils.io import (
    acquire_lock,
    release_lock,
    write,
    remove_content_from_file,
    load,
    chmod,
    remove,
    exists,
    touch,
    get_path_permissions,
    makedirs,
    join,
)
from deling.utils.run import run

log = logging.getLogger(__name__)
default_ssh_path = join(os.path.expanduser("~"), ".ssh")


class SSHKnownHost:
    host = None
    key_type = None
    key = None

    def __init__(self, host, key_type, key):
        self.host = host
        self.key_type = key_type
        self.key = key

    def __str__(self):
        return "{} {} {}".format(self.host, self.key_type, self.key)


class SSHAuthenticator:
    def __init__(
        self,
        ssh_credentials_kwargs: None | dict = None,
        ssh_store_kwargs: None | dict = None,
    ):
        if ssh_credentials_kwargs is None:
            ssh_credentials_kwargs = {}
        if ssh_store_kwargs is None:
            ssh_store_kwargs = {}

        self._credentials = SSHCredentials(**ssh_credentials_kwargs)
        self._credentials_store = SSHCredentialsStore(**ssh_store_kwargs)
        self._is_prepared = False

    @property
    def credentials(self):
        return self._credentials

    @property
    def credentials_store(self):
        return self._credentials_store

    @property
    def is_prepared(self):
        return self._is_prepared

    def get_known_host(self, host, port=22, knownhost_salt=None):
        # Inspired by https://github.dev/ParallelSSH/ssh2-python/blob/692bbbf0d8f4be6256a8c3fb0c7d20a99c6fd095/examples/example_host_key_verification.py#L17
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if isinstance(port, str):
            port = int(port)
        sock.connect((host, port))
        known_host = None
        try:
            session = Session()
            session.handshake(sock)
            # Retrieve the host key
            host_key, key_type = session.hostkey()
            server_type_type = None
            if key_type == LIBSSH2_HOSTKEY_TYPE_RSA:
                server_type_type = LIBSSH2_KNOWNHOST_KEY_SSHRSA
            if key_type == LIBSSH2_HOSTKEY_TYPE_ECDSA_256:
                server_type_type = LIBSSH2_KNOWNHOST_KEY_ECDSA_256
            if key_type == LIBSSH2_HOSTKEY_TYPE_ECDSA_384:
                server_type_type = LIBSSH2_KNOWNHOST_KEY_ECDSA_384
            if key_type == LIBSSH2_HOSTKEY_TYPE_ECDSA_521:
                server_type_type = LIBSSH2_KNOWNHOST_KEY_ECDSA_521
            if key_type == LIBSSH2_HOSTKEY_TYPE_ED25519:
                server_type_type = LIBSSH2_KNOWNHOST_KEY_ED25519

            if knownhost_salt:
                host_format = LIBSSH2_KNOWNHOST_TYPE_SHA1
                key_format = LIBSSH2_KNOWNHOST_KEYENC_BASE64
            else:
                host_format = LIBSSH2_KNOWNHOST_TYPE_PLAIN
                key_format = LIBSSH2_KNOWNHOST_KEYENC_RAW

            type_mask = key_format | host_format | server_type_type
            # encoded_hostkey = b64encode(host_key)
            known_host = session.knownhost_init()
        except Exception as err:
            print("Failed to get known host: {}".format(err))
            return False
        finally:
            sock.close()
        if not known_host:
            return None

        # https://www.ibm.com/docs/en/zos/2.4.0?topic=daemon-ssh-known-hosts-file-format
        if str(port) != "22":
            known_hostname = bytes("[{}]:{}".format(host, port), encoding="utf-8")
        else:
            known_hostname = bytes(host, encoding="utf-8")

        salt = None
        if host_format == LIBSSH2_KNOWNHOST_TYPE_SHA1:
            known_hostname = base64.b64encode(known_hostname)
            # Salt must also be base64 encoded
            salt = base64.b64encode(bytes(knownhost_salt, encoding="utf-8"))

        if key_format == LIBSSH2_KNOWNHOST_KEYENC_BASE64:
            if not isinstance(host_key, bytes):
                host_key = bytes(host_key, encoding="utf-8")
            host_key = base64.b64encode(host_key)

        entry = known_host.addc(known_hostname, host_key, type_mask, salt=salt)
        # https://github.com/ParallelSSH/ssh2-python/blob/692bbbf0d8f4be6256a8c3fb0c7d20a99c6fd095/libssh2/libssh2/src/knownhost.c#L997-L998
        # The only place where I could find where the bitwise & is used to resolve/write-out the host key type
        # Comes in the format b'ip algorithm key\n'
        known_host_write_line = known_host.writeline(entry).decode("utf-8")
        return SSHKnownHost(*known_host_write_line.split(" "))

    def prepare(self, endpoint, port=22, knownhost_salt=None):
        # Get the host key of the target endpoint
        ssh_known_host = self.get_known_host(
            endpoint, port=port, knownhost_salt=knownhost_salt
        )
        if not ssh_known_host:
            raise ValueError("Failed to get known host")

        known_host_file_path = join(os.path.expanduser("~"), ".ssh", "known_hosts")
        # Ensure that the directory exists
        known_host_dir = os.path.dirname(known_host_file_path)
        if not exists(known_host_dir):
            if not makedirs(known_host_dir):
                raise RuntimeError(
                    "Failed to create the known hosts directory which does not exist"
                )
        known_host_dir_permissions = get_path_permissions(known_host_dir)
        if known_host_dir_permissions != "0o700":
            if not chmod(known_host_dir, 0o700):
                raise RuntimeError(
                    "Failed to change the permissions of the known hosts directory"
                )

        if not exists(known_host_file_path):
            created_known_hosts = touch(known_host_file_path)
            if not created_known_hosts:
                raise RuntimeError(
                    "Failed to create the known hosts file which does not exist"
                )
            known_host_permissions = get_path_permissions(known_host_file_path)
            if not known_host_permissions:
                raise RuntimeError(
                    "Failed to get the permissions of the known hosts file"
                )
            if known_host_permissions != "0o600":
                changed_permissions = chmod(known_host_file_path, 0o600)
                if not changed_permissions:
                    raise RuntimeError(
                        "Failed to change the permissions of the known hosts file"
                    )

        if str(ssh_known_host) not in self.get_known_hosts(known_host_file_path):
            if self.add_to_known_hosts(known_host_file_path, ssh_known_host):
                self._is_prepared = True
            else:
                raise ValueError("Failed to add to known hosts")
        else:
            self._is_prepared = True
        return self.is_prepared

    def authenticate(self, session):
        # Ensure that libssh2 receives the correct types
        if not self.credentials.password:
            passphrase = ""
        else:
            if not isinstance(self.credentials.password, str):
                passphrase = str(self.credentials.password)
            else:
                passphrase = self.credentials.password
        # Use private key authentication if a private key is provided
        if self.credentials.private_key:
            if self.credentials.public_key:
                if isinstance(self.credentials.public_key, str):
                    publickeyfiledata = bytes(
                        self.credentials.public_key, encoding="utf-8"
                    )
                elif isinstance(self.credentials.public_key, bytes):
                    publickeyfiledata = self.credentials.public_key
                else:
                    raise TypeError("public_key must be a string or bytes")
            else:
                publickeyfiledata = None
            try:
                session.userauth_publickey_frommemory(
                    self.credentials.username,
                    bytes(self.credentials.private_key, encoding="utf-8"),
                    passphrase=passphrase,
                    publickeyfiledata=publickeyfiledata,
                )
            except Exception as err:
                print(
                    "Failed to authenticate with private key in-memory: {}".format(err)
                )
                return False
        elif self.credentials.private_key_file:
            if not self.credentials_store.exists(
                self.credentials, check_public_key_file=True
            ):
                raise RuntimeError(
                    "Failed to find the credentials in: {}, required for ssh key file authentication".format(
                        self.credentials_store.path
                    )
                )

            try:
                session.userauth_publickey_fromfile(
                    self.credentials.username,
                    join(
                        self.credentials_store.path,
                        self.credentials.private_key_file,
                    ),
                    passphrase=passphrase,
                    publickey=join(
                        self.credentials_store.path,
                        self.credentials.public_key_file,
                    ),
                )
            except Exception as err:
                print(
                    "Failed to authenticate with private key file: {} and public key file: {}, err: {}".format(
                        join(
                            self.credentials_store.path,
                            self.credentials.private_key_file,
                        ),
                        join(
                            self.credentials_store.path,
                            self.credentials.public_key_file,
                        ),
                        err,
                    )
                )
                return False
        elif self.credentials.password and passphrase:
            try:
                session.userauth_password(self.credentials.username, passphrase)
            except Exception as err:
                print("Failed to authenticate with password: {}".format(err))
                return False
        else:
            raise ValueError("No valid authentication method found")
        return True

    def cleanup(self, endpoint):
        credentials_removed = self.remove_credentials()
        known_host_removed = self.remove_from_known_hosts(endpoint)

        if credentials_removed and known_host_removed:
            self._credentials = None
            self._is_prepared = False
            return True
        return False

    def add_to_authorized(self, path=None):
        if not path:
            path = join(os.path.expanduser("~"), ".ssh", "authorized_keys")
        authorized_str = "{}\n".format(self.credentials.public_key)
        lock_path = "{}_lock".format(path)
        try:
            authorized_lock = acquire_lock(lock_path)
            if write(path, authorized_str, mode="a"):
                return True
        except Exception as err:
            print("Failed to add to authorized_keys: {}".format(err))
        finally:
            release_lock(authorized_lock)
        return False

    def get_authorized(self, path=None):
        if not path:
            path = join(os.path.expanduser("~", ".ssh", "authorized_keys"))
        content = [key.replace("\n", "") for key in load(path, readlines=True)]
        return content

    def remove_from_authorized(self, path=None):
        if not path:
            path = join(os.path.expanduser("~"), ".ssh", "authorized_keys")
        lock_path = "{}_lock".format(path)
        try:
            authorized_lock = acquire_lock(lock_path)
            if not remove_content_from_file(path, self.credentials.public_key):
                return False
        except Exception as err:
            print("Failed to remove from authorized_keys: {}".format(err))
        finally:
            release_lock(authorized_lock)
        return True

    def add_to_known_hosts(self, path, ssh_known_host):
        lock_path = "{}_lock".format(path)
        known_host_str = "{}".format(ssh_known_host)
        try:
            known_hosts_lock = acquire_lock(lock_path)
            if write(path, known_host_str, mode="+a"):
                return True
        except Exception as err:
            print("Failed to add to known_hosts: {}".format(err))
        finally:
            release_lock(known_hosts_lock)
        return False

    def get_known_hosts(self, path):
        return load(path, readlines=True)

    def remove_from_known_hosts(self, endpoint):
        path = join(os.path.expanduser("~"), ".ssh", "known_hosts")
        lock_path = "{}_lock".format(path)
        try:
            known_hosts_lock = acquire_lock(lock_path)
            if not remove_content_from_file(path, endpoint):
                return False
        except Exception as err:
            print("Failed to remove from known_hosts: {}".format(err))
        finally:
            release_lock(known_hosts_lock)
        return True

    def store_credentials(self):
        return self.credentials_store.save(self.credentials)

    def remove_credentials(self):
        return self.credentials_store.remove(self.credentials)


class SSHCredentials:
    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        private_key: str | None = None,
        private_key_file: str | None = None,
        public_key: str | None = None,
        public_key_file: str | None = None,
        certificate: str | None = None,
        certificate_file: str | None = None,
    ):
        self._username = username
        self._password = password
        self._private_key = private_key
        self._private_key_file = private_key_file
        self._public_key = public_key
        self._public_key_file = public_key_file
        self._certificate = certificate
        self._certificate_file = certificate_file

    def __eq__(self, other) -> bool:
        if not isinstance(other, SSHCredentials):
            return False
        return (
            self.username == other.username
            and self.password == other.password
            and self.private_key == other.private_key
            and self.private_key_file == other.private_key_file
            and self.public_key == other.public_key
            and self.public_key_file == other.public_key_file
            and self.certificate == other.certificate
            and self.certificate_file == other.certificate_file
        )

    @property
    def username(self) -> str | None:
        return self._username

    @username.setter
    def username(self, username: str | None) -> None:
        self._username = username

    @property
    def password(self) -> str | None:
        return self._password

    @password.setter
    def password(self, password: str | None) -> None:
        self._password = password

    @property
    def private_key(self) -> str | None:
        return self._private_key

    @private_key.setter
    def private_key(self, private_key: str | None) -> None:
        self._private_key = private_key

    @property
    def private_key_file(self) -> str | None:
        return self._private_key_file

    @private_key_file.setter
    def private_key_file(self, private_key_file: str | None) -> None:
        self._private_key_file = private_key_file

    @property
    def public_key(self) -> str | None:
        return self._public_key

    @public_key.setter
    def public_key(self, public_key: str | None) -> None:
        self._public_key = public_key

    @property
    def public_key_file(self) -> str | None:
        return self._public_key_file

    @public_key_file.setter
    def public_key_file(self, public_key_file: str | None) -> None:
        self._public_key_file = public_key_file

    @property
    def certificate(self) -> str | None:
        return self._certificate

    @certificate.setter
    def certificate(self, certificate: str | None) -> None:
        self._certificate = certificate

    @property
    def certificate_file(self) -> str | None:
        return self._certificate_file

    @certificate_file.setter
    def certificate_file(self, certificate_file: str | None) -> None:
        self._certificate_file = certificate_file

    def files(self) -> dict[str, str]:
        files_ = {}
        if self.private_key_file is not None and self.private_key_file:
            files_["private_key_file"] = self.private_key_file
        if self.public_key_file is not None and self.public_key_file:
            files_["public_key_file"] = self.public_key_file
        if self.certificate_file is not None and self.certificate_file:
            files_["certificate_file"] = self.certificate_file
        return files_

    def to_dict(self) -> dict[str, str | None]:
        return {
            "username": self.username,
            "password": self.password,
            "private_key": self.private_key,
            "private_key_file": self.private_key_file,
            "public_key": self.public_key,
            "public_key_file": self.public_key_file,
            "certificate": self.certificate,
            "certificate_file": self.certificate_file,
        }

    @classmethod
    def validate_dict(cls, ssh_credentials_dict: dict) -> (bool, str):
        if not isinstance(ssh_credentials_dict, dict):
            return False, "SSH credentials must be a dictionary"

        if (
            "username" in ssh_credentials_dict
            and ssh_credentials_dict["username"] is not None
            and not isinstance(ssh_credentials_dict["username"], str)
        ):
            return False, "SSH credentials username must be a string"
        if (
            "password" in ssh_credentials_dict
            and ssh_credentials_dict["password"] is not None
            and not isinstance(ssh_credentials_dict["password"], str)
        ):
            return False, "SSH credentials password must be a string"
        if (
            "private_key" in ssh_credentials_dict
            and ssh_credentials_dict["private_key"] is not None
            and not isinstance(ssh_credentials_dict["private_key"], str)
        ):
            return False, "SSH credentials private_key must be a string"
        if (
            "private_key_file" in ssh_credentials_dict
            and ssh_credentials_dict["private_key_file"] is not None
            and not isinstance(ssh_credentials_dict["private_key_file"], str)
        ):
            return False, "SSH credentials private_key_file must be a string"
        if (
            "public_key" in ssh_credentials_dict
            and ssh_credentials_dict["public_key"] is not None
            and not isinstance(ssh_credentials_dict["public_key"], str)
        ):
            return False, "SSH credentials public_key must be a string"
        return True, "SSH credentials is valid"

    @classmethod
    def from_dict(cls, ssh_credentials_dict: dict[str, str | None]) -> "SSHCredentials":
        return cls(**ssh_credentials_dict)


class SSHCredentialsStore:
    def __init__(self, path: None | str = None):
        if path is None:
            self._path = default_ssh_path
        else:
            self._path = path

        created, err = self._init_path()
        if not created:
            log.error(err)
            raise RuntimeError(err)

    def _init_path(self) -> tuple[bool, str | None]:
        return makedirs(self.path, mode=0o700, exist_ok=True)

    @property
    def path(self) -> str:
        return self._path

    def save(self, ssh_credentials: SSHCredentials) -> bool:
        # Private key file
        if (
            ssh_credentials.private_key_file is not None
            and ssh_credentials.private_key_file
        ):
            destination = join(self.path, ssh_credentials.private_key_file)
            wrote, wrote_err = write(destination, ssh_credentials.private_key)
            if not wrote:
                log.error(wrote_err)
                return False

            chmoded, chmod_err = chmod(destination, 0o600)
            if not chmoded:
                log.error(chmod_err)
                return False

        # Public key file
        if (
            ssh_credentials.public_key_file is not None
            and ssh_credentials.public_key_file
        ):
            destination = join(self.path, ssh_credentials.public_key_file)
            wrote, wrote_err = write(destination, ssh_credentials.public_key)
            if not wrote:
                log.error(wrote_err)
                return False

            chmoded, chmod_err = chmod(destination, 0o644)
            if not chmoded:
                log.error(chmod_err)
                return False
        # Certicicate file
        if (
            ssh_credentials.certificate_file is not None
            and ssh_credentials.certificate_file
        ):
            destination = join(self.path, ssh_credentials.certificate_file)
            wrote, wrote_err = write(destination, ssh_credentials.certificate)
            if not wrote:
                log.error(wrote_err)
                return False

            chmoded, chmod_err = chmod(destination, 0o644)
            if not chmoded:
                log.error(chmod_err)
                return False
        return True

    def load(self, ssh_credentials: SSHCredentials) -> None:
        # Private key file
        if (
            ssh_credentials.private_key_file is not None
            and ssh_credentials.private_key_file
        ):
            private_key, private_key_err = load(
                join(self.path, ssh_credentials.private_key_file)
            )
            if private_key and private_key_err is None:
                ssh_credentials.private_key = private_key

        # Public key file
        if (
            ssh_credentials.public_key_file is not None
            and ssh_credentials.public_key_file
        ):
            public_key, public_key_err = load(
                join(self.path, ssh_credentials.public_key_file)
            )
            if public_key and public_key_err is None:
                ssh_credentials.public_key = public_key
        # Certificate file
        if (
            ssh_credentials.certificate_file is not None
            and ssh_credentials.certificate_file
        ):
            certificate, certificate_err = load(
                join(self.path, ssh_credentials.certificate_file)
            )
            if certificate and certificate_err is None:
                ssh_credentials.certificate = certificate

    def remove(self, ssh_credentials: SSHCredentials) -> bool:
        for file_path in ssh_credentials.files().values():
            full_path = join(self.path, file_path)
            removed, remove_err = remove(full_path)
            if not removed:
                log.error(remove_err)
                return False
        return True

    def exists(
        self,
        ssh_credentials: SSHCredentials,
        check_private_key_file: bool = True,
        check_public_key_file: bool = False,
        check_certificate_file: bool = False,
    ):
        if check_private_key_file:
            private_key_file = join(self.path, ssh_credentials.private_key_file)
            if not exists(private_key_file):
                return False

        if check_public_key_file:
            public_key_file = join(self.path, ssh_credentials.public_key_file)
            if not exists(public_key_file):
                return False

        if check_certificate_file:
            certificate_file = join(self.path, ssh_credentials.certificate_file)
            if not exists(certificate_file):
                return False
        return True


def gen_ssh_key_pair(
    key_type="ed25519",
    size=4096,
    ssh_dir_path=default_ssh_path,
    key_name="id_ed25519",
    format_output_str=False,
    password="",
):
    generate_key_path = join(ssh_dir_path, key_name)
    generate_command = [
        "ssh-keygen",
        "-t",
        key_type,
        "-b",
        str(size),
        "-f",
        generate_key_path,
        "-N",
        password,
    ]

    result = run(
        generate_command,
        format_output_str=format_output_str,
    )
    if result["returncode"] == 0:
        return True
    return False
