import os

# Redirect package path to the sibling lib/ directory
__path__ = [os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lib'))]
