import os

# Redirect package path to the sibling impl/ directory
__path__ = [os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'impl'))]
