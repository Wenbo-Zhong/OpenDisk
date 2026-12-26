import sys

if (
    __name__ == "__main__"
    and len(sys.argv) == 3
    and sys.argv[1] == "--opendisk-picture-worker"
):
    from opendisk.picture_codec import worker_main

    sys.exit(worker_main(sys.argv[2]))

if __name__ == "__main__":
    from opendisk.mcp_server import main

    main()
