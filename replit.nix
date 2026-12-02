{ pkgs }: {
  deps = [
    pkgs.python311
    pkgs.python311Packages.pip
    pkgs.nodejs
    pkgs.nodePackages.npm
    pkgs.libopus
    pkgs.ffmpeg
    pkgs.git
    pkgs.sqlite
  ];
}
