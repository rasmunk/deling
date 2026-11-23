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

import unittest
import os
import random
from deling.authenticators.ssh import (
    SSHAuthenticator,
    SSHCredentials,
    SSHCredentialsStore,
)
from deling.io.datastores.core import SFTPStore
from deling.utils.io import exists, makedirs, removedirs, write, chmod
from deling.authenticators.ssh import (
    gen_ssh_key_pair,
)
from helpers import (
    make_container,
    wait_for_container_output,
    remove_container,
    wait_for_session,
)

IMAGE_OWNER = "ucphhpc"
IMAGE_NAME = "ssh-mount-dummy"
IMAGE_TAG = "latest"
IMAGE = "".join([IMAGE_OWNER, "/", IMAGE_NAME, ":", IMAGE_TAG])


class AuthenticationTestCases:
    def test_username_password_authentication(self):
        datastore = SFTPStore(
            host=self.host,
            port="{}".format(self.random_ssh_port),
            authenticator=SSHAuthenticator(
                ssh_credentials_kwargs=dict(
                    username=self.ssh_credentials.username,
                    password=self.ssh_credentials.password,
                ),
            ),
        )
        self.assertTrue(datastore.is_connected())
        datastore.disconnect()
        self.assertFalse(datastore.is_connected())

    def test_ed25519_file_key_authentication(self):
        datastore = SFTPStore(
            host=self.host,
            port="{}".format(self.random_ssh_port),
            authenticator=SSHAuthenticator(
                ssh_credentials_kwargs=dict(
                    username=self.ssh_credentials.username,
                    private_key_file=self.ssh_credentials.private_key_file,
                    public_key_file=self.ssh_credentials.public_key_file,
                ),
                ssh_store_kwargs=dict(path=self.ssh_store.path),
            ),
        )
        self.assertTrue(datastore.is_connected())
        datastore.disconnect()
        self.assertFalse(datastore.is_connected())

    def test_ed25519_key_memory_authentication(self):
        datastore = SFTPStore(
            host=self.host,
            port="{}".format(self.random_ssh_port),
            authenticator=SSHAuthenticator(
                ssh_credentials_kwargs=dict(
                    username=self.ssh_credentials.username,
                    private_key=self.ssh_credentials.private_key,
                    public_key=self.ssh_credentials.public_key,
                ),
                ssh_store_kwargs=dict(path=self.ssh_store.path),
            ),
        )
        self.assertTrue(datastore.is_connected())
        datastore.disconnect()
        self.assertFalse(datastore.is_connected())


class SFTPStoreTestAuthentication(AuthenticationTestCases, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.seed = str(random.random())[2:10]
        tmp_test_dir = os.path.join(os.getcwd(), "tests", "tmp")
        cls.test_ssh_dir = os.path.join(tmp_test_dir, "ssh-{}".format(cls.seed))
        if not exists(cls.test_ssh_dir):
            assert makedirs(cls.test_ssh_dir)[0]
        # Start dummy mount container where the public key is an
        # authorized key.
        # Expose a random SSH port on the host that can be used for SSH
        # testing againt the container
        cls.host = "127.0.0.1"
        cls.random_ssh_port = random.randint(2200, 2299)

        # Until ssh2-python supports libssh2 1.11.0,
        # RSA keys are not hashed with SHA256 but with the
        # deprecated and unsecure SHA1
        # https://github.com/ParallelSSH/ssh2-python/issues/183
        # https://github.com/libssh2/libssh2/releases/tag/libssh2-1.11.0
        # For now, use ED25519 keys"

        # Create an ssh key pair for testing
        key_type = "ed25519"
        key_name = "id_{}_{}".format(key_type, cls.seed)

        cls.ssh_store = SSHCredentialsStore(path=cls.test_ssh_dir)
        cls.ssh_credentials = SSHCredentials(
            username="mountuser",
            password="Passw0rd!",
            private_key_file=key_name,
            public_key_file="{}.pub".format(key_name),
        )
        assert cls.ssh_credentials is not None
        assert gen_ssh_key_pair(
            ssh_dir_path=cls.ssh_store.path,
            key_name=cls.ssh_credentials.private_key_file,
            key_type=key_type,
        )
        assert cls.ssh_store.exists(cls.ssh_credentials)
        cls.ssh_store.load(cls.ssh_credentials)
        assert cls.ssh_credentials.private_key is not None
        assert cls.ssh_credentials.public_key is not None

        # Create an authorized key file that can be mounted inside the
        # dummy mount container.
        cls.authorized_key_file = os.path.join(cls.test_ssh_dir, "authorized_keys")
        assert write(cls.authorized_key_file, cls.ssh_credentials.public_key)
        assert chmod(cls.authorized_key_file, 0o600)

        public_key_file_path = os.path.join(
            cls.ssh_store.path, cls.ssh_credentials.public_key_file
        )
        assert exists(public_key_file_path)

        ssh_dummy_cont = {
            "image": IMAGE,
            "detach": True,
            "ports": {22: cls.random_ssh_port},
            "volumes": [
                "{}:/authorized-keys/{}".format(public_key_file_path, key_name)
            ],
        }
        cls.container = make_container(ssh_dummy_cont)
        assert cls.container
        assert cls.container.status == "running"
        assert wait_for_container_output(cls.container.id, "Running the OpenSSH Server")
        assert wait_for_session(cls.host, cls.random_ssh_port, max_attempts=10)

    @classmethod
    def tearDownClass(cls):
        # Remove container
        assert remove_container(cls.container.id)
        # Remove every file from test_ssh_dir
        if exists(cls.test_ssh_dir):
            assert removedirs(cls.test_ssh_dir, recursive=True)
